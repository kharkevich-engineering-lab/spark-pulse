"""The doctor's catalogue of checks: its shape, its promise that nothing is sent
to a node as a command line, and the fleet and helper rules. Pure — nothing here
touches a node."""

from __future__ import annotations

from spark_pulse.agent import diagnosis
from spark_pulse.agent import doctor_checks as dc
from spark_pulse.agent.doctor_checks import (
    CATEGORIES,
    CHECKS,
    PRIVILEGES,
    TIERS,
    Check,
    CheckContext,
    Finding,
    FleetCheck,
    FleetFinding,
    Reads,
    Row,
)


def test_ids_are_unique_and_every_check_is_classified():
    ids = [c.id for c in CHECKS]
    assert len(ids) == len(set(ids))
    for check in CHECKS:
        assert check.category in CATEGORIES, check.id
        assert check.tier in TIERS, check.id
        assert check.privilege in PRIVILEGES, check.id


def test_every_check_names_a_read_the_agent_has():
    """A check is a name the agent knows, never a line of text for a shell."""
    for check in CHECKS:
        assert check.read in diagnosis.READS, check.id
    assert not hasattr(CHECKS[0], "commands")


def test_check_for_finds_by_id():
    assert dc.check_for("disk").id == "disk"
    assert dc.check_for("no-such-check") is None


def test_a_transport_failure_is_unknown_with_the_reason_never_ok():
    check = dc.check_for("clock")
    finding = dc.evaluate_reads(
        check,
        Reads(reachable=False, error="the stream is gone"),
        CheckContext(now=0.0),
        channel="agent",
    )
    assert finding.status == "unknown"
    assert finding.detail == "the stream is gone"
    assert (finding.channel, finding.category, finding.tier) == (
        "agent",
        "host",
        "light",
    )


def test_a_read_the_agent_could_not_take_is_unknown_in_the_operators_words():
    finding = dc.evaluate_reads(
        dc.check_for("disk"),
        Reads(status="unknown", reason="unmeasured"),
        CheckContext(),
        channel="agent",
    )
    assert finding.status == "unknown"
    assert finding.detail == dc.REASON_WORDS["unmeasured"]


def test_a_clock_the_node_did_not_report_is_unknown():
    finding = dc.evaluate_reads(
        dc.check_for("clock"), Reads(), CheckContext(now=0.0), channel="agent"
    )
    assert finding.status == "unknown"


def test_a_helper_read_check_with_no_dispatcher_is_unknown_needs_the_helper():
    ran: list[str] = []

    def evaluate(reads, ctx):  # pragma: no cover - must not be reached
        ran.append("evaluated")
        return Finding("kernel-log", "ok", "fine")

    check = Check(
        "kernel-log",
        "kernel",
        "full",
        "kernel_log",
        evaluate,
        privilege="helper-read",
        helper_action="ReadKernelLog",
    )
    finding = dc.evaluate_reads(check, Reads(), CheckContext(), channel="agent")
    assert finding.status == "unknown"
    assert "needs the helper" in finding.detail
    assert "ReadKernelLog" in finding.detail
    assert not ran


def test_the_context_carries_previous_so_delta_checks_are_pure():
    def evaluate(reads, ctx):
        now = float(reads.get("errors"))
        before = (ctx.previous or {}).get("errors")
        if before is None:
            return Finding("errs", "ok", "first reading")
        return Finding("errs", "warn" if now > before else "ok", f"{now - before:+.0f}")

    check = Check("errs", "kernel", "light", "errs", evaluate)
    reads = Reads(values={"errors": 7})
    first = dc.evaluate_reads(check, reads, CheckContext(), channel="agent")
    again = dc.evaluate_reads(
        check, reads, CheckContext(previous={"errors": 3.0}), channel="agent"
    )
    assert first.detail == "first reading"
    assert again.status == "warn"


def test_a_fleet_check_over_a_pair_attaches_a_finding_to_each_node_it_concerns():
    def evaluate(readings):
        seen = {
            node: checks["clock"].get("epoch_seconds")
            for node, checks in readings.items()
        }
        if len(set(seen.values())) == 1:
            return []
        return [
            FleetFinding(
                tuple(sorted(seen)),
                Finding("stub-skew", "warn", f"clocks differ: {seen}"),
            )
        ]

    stub = FleetCheck("stub-skew", "host", evaluate)
    readings = {
        "node-a": {"clock": Reads(values={"epoch_seconds": 100})},
        "node-b": {"clock": Reads(values={"epoch_seconds": 400})},
    }
    found = dc.evaluate_fleet(readings, [stub])
    assert len(found) == 1
    assert found[0].node_ids == ("node-a", "node-b")
    assert found[0].finding.status == "warn"
    assert found[0].finding.category == "host"
    assert dc.evaluate_fleet({"node-a": readings["node-a"]}, [stub]) == []


def _linger(**values):
    return Reads(values={"user": "alex", **values})


def test_a_macs_unit_is_its_launchd_job_and_it_has_no_lingering():
    check = dc.check_for("unit")

    def judged(running):
        reads = Reads(
            values={"launchd_job": "com.sparkpulse.agent", "launchd_running": running}
        )
        return dc.evaluate_reads(check, reads, CheckContext(), channel="agent")

    assert judged(True).ok
    assert judged(False).status == "broken"
    assert "systemctl" not in (judged(False).remedy or "")


def test_a_mac_has_only_the_checks_that_mean_something_on_one():
    mac = {c.id for c in dc.CHECKS if c.runs_on(CheckContext(system="darwin"))}
    assert mac == {
        "unit",
        "disk",
        "clock",
        "model-disk",
        "memory-pressure",
        "sleep",
        "boot",
    }
    linux = {c.id for c in dc.CHECKS if c.runs_on(CheckContext())}
    assert {"docker-socket", "linger", "swap", "gpu-driver"} <= linux
    assert not linux & {"memory-pressure", "sleep"}


def test_a_macs_model_disk_does_not_ask_for_a_container_runtime():
    from spark_pulse.agent.doctor_checks.model import Row

    cache = Row("hf-cache", "fs", {"free_bytes": 400 * 1024**3, "exact": True})
    found = dc.evaluate_reads(
        dc.check_for("model-disk"),
        Reads(values={"problem": "neither docker nor podman"}, rows=(cache,)),
        CheckContext(system="darwin"),
        channel="agent",
    )
    assert found.ok and "docker" not in found.detail


def _mac(check, **values):
    return dc.evaluate_reads(
        dc.check_for(check),
        Reads(values=values),
        CheckContext(system="darwin"),
        channel="agent",
    )


def test_memory_pressure_is_macoss_own_verdict():
    assert _mac("memory-pressure", pressure_level=1, available_percent=9).ok
    assert _mac("memory-pressure", pressure_level=2).status == "warn"
    assert _mac("memory-pressure", pressure_level=4).status == "broken"
    assert _mac("memory-pressure", sleep_minutes=0).status == "unknown"


def test_a_mac_that_sleeps_by_itself_is_warned_about():
    assert _mac("sleep", sleep_minutes=0).ok
    warned = _mac("sleep", sleep_minutes=10)
    assert warned.status == "warn" and "10 idle minutes" in warned.detail
    assert warned.remedy == "sudo pmset -c sleep 0"
    assert _mac("sleep", pressure_level=1).status == "unknown"


def test_a_mac_that_waits_for_a_login_is_warned_about():
    assert _mac("boot", boot_job=True, auto_login=False).ok
    assert _mac("boot", boot_job=False, auto_login=True).ok
    warned = _mac("boot", boot_job=False, auto_login=False)
    assert warned.status == "warn" and "install --boot-only" in warned.remedy
    # An agent from before this check says neither.
    assert _mac("boot", sleep_minutes=0).status == "unknown"


def test_an_unreadable_linger_is_unknown_not_a_fault():
    check = dc.check_for("linger")
    # A system unit does not depend on lingering, whatever loginctl says.
    assert dc.evaluate_reads(
        check,
        _linger(user_active="inactive", system_active="active", linger_ok=False),
        CheckContext(),
        channel="agent",
    ).ok
    finding = dc.evaluate_reads(
        check,
        _linger(
            user_active="inactive",
            system_active="inactive",
            linger_ok=False,
            linger_message="Failed to query: Access denied",
        ),
        CheckContext(),
        channel="agent",
    )
    assert finding.status == "unknown"
    assert finding.detail.startswith("could not read lingering")
    assert finding.verdict == dc.NOTHING_TO_DO


def test_the_disk_check_looks_where_the_installer_put_the_identity():
    from spark_pulse.agent.bootstrap import paths_for
    from spark_pulse.agent.bootstrap_probe import NodeCapabilities
    from spark_pulse.agent.doctor_checks import node

    home = NodeCapabilities(home="~", user="u", uid=1)
    assert node.USER_IDENTITY_DIR == paths_for("user", home).identity_dir
    assert node.SYSTEM_IDENTITY_DIR == paths_for("system", home).identity_dir


def test_ssh_only_are_the_identity_and_reachability_checks():
    assert dc.SSH_ONLY == ("identity", "reachability")
    for check_id in dc.SSH_ONLY:
        assert dc.check_for(check_id) is None


def test_the_agent_service_is_the_only_thing_a_login_reads_for_a_silent_agent():
    assert dc.AGENT_SERVICE_CHECKS == {"unit", "linger"}
    for check_id in dc.AGENT_SERVICE_CHECKS:
        assert dc.check_for(check_id) is not None


def test_the_docker_socket_check_does_not_apply_to_podman():
    check = dc.check_for("docker-socket")
    assert check.applies(CheckContext(runtime="docker"))
    assert not check.applies(CheckContext(runtime="podman"))


def test_a_runtime_the_agent_could_not_read_is_not_judged_as_docker():
    from spark_pulse.agent import agent_pb2 as pb

    check = dc.check_for("docker-socket")
    unknown = pb.NodeFacts(container_runtime_unknown="the daemon did not answer")
    assert not check.applies(CheckContext(runtime="", facts=unknown))
    # A last known answer is still an answer.
    assert check.applies(CheckContext(runtime="docker", facts=unknown))
    # No reason given: empty means no daemon answered, as before.
    assert check.applies(CheckContext(runtime="", facts=pb.NodeFacts()))


def test_the_control_node_leaves_the_daemon_to_the_runtime_check():
    assert not dc.check_for("docker-socket").applies(CheckContext(control_node=True))


def test_the_control_node_has_no_unit_of_its_own():
    for check_id in ("unit", "linger"):
        assert not dc.check_for(check_id).applies(CheckContext(control_node=True))
    assert dc.check_for("disk").applies(CheckContext(control_node=True))


def test_reads_are_typed_and_a_missing_value_is_empty_never_a_guess():
    reads = Reads(
        values={"n": 3, "on": True, "name": "x", "names": ["a", "b"]},
        rows=(Row("rocep1s0f0", "port"), Row("peer", "other")),
    )
    assert reads.text("name") == "x" and reads.text("absent") == ""
    assert reads.flag("on") and not reads.flag("absent")
    assert reads.listing("names") == ("a", "b") and reads.listing("n") == ()
    assert [r.subject for r in reads.rows_of("port")] == ["rocep1s0f0"]
