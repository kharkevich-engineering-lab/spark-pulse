"""The doctor's catalogue of checks: its shape, its read-only promise, and the
fleet and helper rules. Pure — nothing here touches a node."""

from __future__ import annotations

import re

from spark_pulse.agent import doctor_checks as dc
from spark_pulse.agent.doctor_checks import (
    CATEGORIES,
    CHECKS,
    NEEDS,
    PRIVILEGES,
    TIERS,
    Check,
    CheckContext,
    Finding,
    FleetCheck,
    FleetFinding,
    Outcome,
)

#: Commands that would change a node. ``sudo -n -l`` (#266's ``agent-privilege``)
#: only lists the policy, and is the one named exception when that check lands.
FORBIDDEN_WORDS = re.compile(
    r"(?<![\w-])(sudo|rm|mv|chmod|chown|tee)(?![\w-])"
    r"|systemctl(\s+--user)?\s+(start|stop|restart|enable|disable)\b"
)
ALLOWED_SUDO = {"agent-privilege"}


def _redirects(command: str) -> list[str]:
    stripped = command.replace("2>/dev/null", "")
    return re.findall(r"[<>]", stripped)


def test_ids_are_unique_and_every_check_is_classified():
    ids = [c.id for c in CHECKS]
    assert len(ids) == len(set(ids))
    for check in CHECKS:
        assert check.category in CATEGORIES, check.id
        assert check.tier in TIERS, check.id
        assert check.privilege in PRIVILEGES, check.id
        assert set(check.needs) <= set(NEEDS), check.id
        assert check.commands, check.id


def test_check_for_finds_by_id():
    assert dc.check_for("disk").id == "disk"
    assert dc.check_for("no-such-check") is None


def test_every_catalogued_command_is_read_only():
    for check in CHECKS:
        for command in check.commands:
            if check.id in ALLOWED_SUDO:
                continue
            assert not FORBIDDEN_WORDS.search(command), (check.id, command)
            assert not _redirects(command), (check.id, command)


def test_the_ratchet_catches_what_it_is_for():
    for bad in (
        "sudo -n true",
        "echo x > /etc/y",
        "rm -rf /tmp/x",
        "systemctl restart docker",
        "systemctl --user disable x",
        "cat /etc/passwd | tee /tmp/a",
    ):
        assert FORBIDDEN_WORDS.search(bad) or _redirects(bad), bad
    assert not FORBIDDEN_WORDS.search("systemctl --user is-active x")
    assert not _redirects("df -Pk /x 2>/dev/null || df -Pk /y")


def test_a_transport_failure_is_unknown_with_the_reason_never_ok():
    check = dc.check_for("clock")
    finding = dc.evaluate_outputs(
        check,
        [Outcome(reachable=False, error="the stream is gone")],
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


def test_a_command_that_ran_and_failed_is_read_not_hidden():
    finding = dc.evaluate_outputs(
        dc.check_for("clock"),
        [Outcome(reachable=True, returncode=127, stderr="date: not found")],
        CheckContext(now=0.0),
        channel="agent",
    )
    assert finding.status == "unknown"
    assert finding.detail == "date did not answer"


def test_a_helper_read_check_with_no_dispatcher_is_unknown_needs_the_helper():
    ran: list[str] = []

    def evaluate(outputs, ctx):  # pragma: no cover - must not be reached
        ran.append("evaluated")
        return Finding("kernel-log", "ok", "fine")

    check = Check(
        "kernel-log",
        "kernel",
        "full",
        ("dmesg --level=err",),
        evaluate,
        privilege="helper-read",
        helper_action="ReadKernelLog",
    )
    finding = dc.evaluate_outputs(
        check, [Outcome(True, 0, "x")], CheckContext(), channel="agent"
    )
    assert finding.status == "unknown"
    assert "needs the helper" in finding.detail
    assert "ReadKernelLog" in finding.detail
    assert not ran


def test_the_context_carries_previous_so_delta_checks_are_pure():
    def evaluate(outputs, ctx):
        now = float(outputs[0].stdout)
        before = (ctx.previous or {}).get("errors")
        if before is None:
            return Finding("errs", "ok", "first reading")
        return Finding("errs", "warn" if now > before else "ok", f"{now - before:+.0f}")

    check = Check("errs", "kernel", "light", ("cat /x",), evaluate)
    out = [Outcome(True, 0, "7")]
    first = dc.evaluate_outputs(check, out, CheckContext(), channel="agent")
    again = dc.evaluate_outputs(
        check, out, CheckContext(previous={"errors": 3.0}), channel="agent"
    )
    assert first.detail == "first reading"
    assert again.status == "warn"


def test_a_fleet_check_over_a_pair_attaches_a_finding_to_each_node_it_concerns():
    def evaluate(readings):
        seen = {
            node: checks["clock"][0].stdout.strip() for node, checks in readings.items()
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
        "node-a": {"clock": [Outcome(True, 0, "100\n")]},
        "node-b": {"clock": [Outcome(True, 0, "400\n")]},
    }
    found = dc.evaluate_fleet(readings, [stub])
    assert len(found) == 1
    assert found[0].node_ids == ("node-a", "node-b")
    assert found[0].finding.status == "warn"
    assert found[0].finding.category == "host"
    assert dc.evaluate_fleet({"node-a": readings["node-a"]}, [stub]) == []


def test_an_unreadable_linger_is_unknown_not_a_fault():
    check = dc.check_for("linger")
    out = [
        Outcome(True, 3, "inactive\n"),
        Outcome(True, 0, "active\n"),
        Outcome(True, 0, "alex\n"),
        Outcome(True, 1, "", "Failed to query: Access denied"),
    ]
    # A system unit does not depend on lingering, whatever loginctl says.
    assert dc.evaluate_outputs(check, out, CheckContext(), channel="agent").ok
    out[1] = Outcome(True, 3, "inactive\n")
    finding = dc.evaluate_outputs(check, out, CheckContext(), channel="agent")
    assert finding.status == "unknown"
    assert finding.detail.startswith("could not read lingering")
    assert finding.verdict == dc.NOTHING_TO_DO


def test_the_disk_check_looks_where_the_installer_put_the_identity():
    from types import SimpleNamespace

    from spark_pulse.agent.bootstrap import paths_for

    home = SimpleNamespace(home="$HOME", user="u", uid=1)
    command = dc.check_for("disk").commands[0]
    assert paths_for("user", home).identity_dir in command
    assert paths_for("system", home).identity_dir in command


def test_ssh_only_are_the_identity_and_reachability_checks():
    assert dc.SSH_ONLY == ("identity", "reachability")
    for check_id in dc.SSH_ONLY:
        assert dc.check_for(check_id) is None


def test_the_docker_socket_check_does_not_apply_to_podman():
    check = dc.check_for("docker-socket")
    assert check.applies(CheckContext(runtime="docker"))
    assert not check.applies(CheckContext(runtime="podman"))


def test_the_control_node_leaves_the_daemon_to_the_runtime_check():
    assert not dc.check_for("docker-socket").applies(CheckContext(control_node=True))


def test_the_control_node_has_no_unit_of_its_own():
    for check_id in ("unit", "linger"):
        assert not dc.check_for(check_id).applies(CheckContext(control_node=True))
    assert dc.check_for("disk").applies(CheckContext(control_node=True))
