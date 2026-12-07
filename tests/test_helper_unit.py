"""The privileged helper's two units, and the catalogue they are rendered from (#248)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from spark_pulse.agent import helper_pb2, helper_registry
from spark_pulse.agent.bootstrap import (
    BootstrapError,
    helper_unit_properties,
    render_helper_units,
)

HOME = "/home/spark"
SERVE = "spark-pulse-helper.service"
ACTIONS = "spark-pulse-actions.service"
REPO = Path(__file__).resolve().parent.parent


def all_units() -> dict[str, str]:
    return render_helper_units("spark", 1000, HOME, group="spark")


def units() -> dict[str, str]:
    """The two services."""
    return {k: v for k, v in all_units().items() if k.endswith(".service")}


def directives(text: str, key: str) -> list[str]:
    return re.findall(rf"^{key}=(.*)$", text, re.MULTILINE)


def test_both_units_carry_every_hardening_line():
    for name, text in units().items():
        for line in (
            "User=root",
            "NoNewPrivileges=yes",
            "PrivateTmp=yes",
            "ProtectKernelModules=yes",
            "ProtectControlGroups=yes",
            "ProtectSystem=strict",
            "RestrictAddressFamilies=AF_UNIX AF_NETLINK",
            "RuntimeDirectoryMode=0755",
        ):
            assert line in text.splitlines(), f"{name} lacks {line}"
        assert "NoNewPrivileges=no" not in text
        assert "ProtectControlGroups=read-only" not in text


def test_the_serve_unit_filters_syscalls_and_the_actions_unit_does_not():
    assert "SystemCallFilter=@system-service bpf perf_event_open" in units()[SERVE]
    assert "SystemCallFilter" not in units()[ACTIONS]


def test_each_unit_has_its_own_runtime_directory():
    rendered = units()
    serve = directives(rendered[SERVE], "RuntimeDirectory")
    actions = directives(rendered[ACTIONS], "RuntimeDirectory")
    assert serve == ["spark-pulse-helper"]
    assert actions == ["spark-pulse-actions"]
    assert serve != actions


def test_each_service_is_socket_activated_by_its_own_socket_unit():
    rendered = all_units()
    assert sorted(rendered) == [
        "spark-pulse-actions.service",
        "spark-pulse-actions.socket",
        "spark-pulse-helper.service",
        "spark-pulse-helper.socket",
    ]
    for name, path in (
        ("spark-pulse-helper.socket", "/run/spark-pulse-helper/helper.sock"),
        ("spark-pulse-actions.socket", "/run/spark-pulse-actions/actions.sock"),
    ):
        text = rendered[name]
        assert directives(text, "ListenStream") == [path]
        assert directives(text, "SocketMode") == ["0660"]
        assert directives(text, "SocketUser") == ["root"]
        assert directives(text, "SocketGroup") == ["spark"]
        assert directives(text, "RemoveOnStop") == ["yes"]
    # The listen paths sit in the services' own, distinct runtime directories.
    for service, socket in (
        (SERVE, "spark-pulse-helper.socket"),
        (ACTIONS, "spark-pulse-actions.socket"),
    ):
        runtime = directives(rendered[service], "RuntimeDirectory")[0]
        assert directives(rendered[socket], "ListenStream")[0].startswith(
            f"/run/{runtime}/"
        )
        assert directives(rendered[service], "RuntimeDirectoryPreserve") == ["yes"]
    # Nothing here grants the ability to chown a socket.
    assert "CAP_CHOWN" not in "".join(rendered.values())


def test_restart_policies():
    assert directives(units()[SERVE], "Restart") == ["on-failure"]
    assert directives(units()[ACTIONS], "Restart") == ["always"]


def test_exec_start_names_the_subcommand():
    assert directives(units()[SERVE], "ExecStart")[0].endswith(" serve")
    assert directives(units()[ACTIONS], "ExecStart")[0].endswith(" actions")


def declared(unit: str) -> list[helper_registry.ActionDecl]:
    return helper_registry.hosted_by(unit)


def test_capabilities_are_exactly_the_union_the_hosted_actions_declare():
    for name, unit in ((SERVE, "SERVE"), (ACTIONS, "ACTIONS")):
        want = {c for a in declared(unit) for c in a.capabilities}
        for key in ("CapabilityBoundingSet", "AmbientCapabilities"):
            (value,) = directives(units()[name], key)
            assert set(value.split()) == want, (name, key)
    # Neither unit holds a capability until an action declares one: serve's
    # eBPF set arrives with the probes (#255-#257).
    assert directives(units()[SERVE], "CapabilityBoundingSet") == [""]
    assert directives(units()[ACTIONS], "CapabilityBoundingSet") == [""]


def test_read_write_paths_are_exactly_the_union_the_actions_declare():
    want = {p for a in declared("ACTIONS") for p in a.write_paths}
    assert want == {"/proc/sys/vm/drop_caches", "/proc/sys/vm/compact_memory"}
    got = {p.removeprefix("-") for p in directives(units()[ACTIONS], "ReadWritePaths")}
    assert got == want
    assert directives(units()[SERVE], "ReadWritePaths") == []
    assert "StateDirectory=spark-pulse" in units()[ACTIONS].splitlines()
    assert directives(units()[ACTIONS], "ProtectHome") == ["yes"]
    assert directives(units()[SERVE], "ProtectHome") == ["yes"]


def test_a_home_write_path_is_rendered_against_the_home(monkeypatch):
    declaration = helper_registry.ActionDecl(
        name="Fake",
        field="fake",
        capability="action.fake",
        unit="ACTIONS",
        capabilities=("CAP_CHOWN",),
        write_paths=("~/.cache/spark-pulse",),
        disruptive=False,
    )
    real = helper_registry.actions()
    monkeypatch.setattr(helper_registry, "actions", lambda: real + [declaration])
    text = render_helper_units("spark", 1000, HOME, group="spark")[ACTIONS]
    assert "ReadWritePaths=-/home/spark/.cache/spark-pulse" in text.splitlines()
    assert directives(text, "ProtectHome") == ["read-only"]
    assert "CAP_CHOWN" in directives(text, "CapabilityBoundingSet")[0].split()


@pytest.mark.parametrize("value", ["a\nExecStartPre=/bin/evil", "a\r\nb", "a\x00b"])
def test_newlines_in_interpolated_values_are_refused(value):
    with pytest.raises(BootstrapError):
        render_helper_units("spark", 1000, "/" + value, group="spark")
    with pytest.raises(BootstrapError):
        render_helper_units("spark", 1000, HOME, group="spark", binary="/bin/" + value)
    with pytest.raises(BootstrapError):
        render_helper_units(value, 1000, HOME, group="spark")
    with pytest.raises(BootstrapError):
        render_helper_units("spark", 1000, HOME, group=value)


def test_a_relative_home_and_a_bad_uid_are_refused():
    with pytest.raises(BootstrapError):
        render_helper_units("spark", 1000, "home/spark", group="spark")
    with pytest.raises(BootstrapError):
        render_helper_units("spark", -1, HOME, group="spark")


def test_sandbox_properties_are_the_unit_without_its_run_directives():
    properties = helper_unit_properties(ACTIONS, HOME)
    assert "NoNewPrivileges=yes" in properties
    assert "ReadWritePaths=-/proc/sys/vm/drop_caches" in properties
    assert not any(
        p.startswith(("ExecStart=", "Restart=", "Type=")) for p in properties
    )


def test_every_request_in_the_oneof_declares_all_four_fields():
    oneof = helper_pb2.HelperRequest.DESCRIPTOR.oneofs_by_name["action"]
    assert [a.field for a in helper_registry.actions()] == [
        f.name for f in oneof.fields
    ]
    for decl in helper_registry.actions():
        assert decl.capability, decl.name
        assert decl.unit in ("SERVE", "ACTIONS", "UNIT_UNSPECIFIED"), decl.name
        assert isinstance(decl.capabilities, tuple)
        assert isinstance(decl.write_paths, tuple)
        assert isinstance(decl.disruptive, bool)
    # Only the protocol's own plumbing is hosted by either unit.
    either = {a.name for a in helper_registry.actions() if a.unit == "UNIT_UNSPECIFIED"}
    assert either == {"Hello", "Ping"}


def test_unit_for_picks_the_hosting_unit():
    assert helper_registry.unit_for("WriteKernelKnobs") == "ACTIONS"
    assert helper_registry.unit_for("PollEvents") == "SERVE"
    with pytest.raises(KeyError):
        helper_registry.unit_for("DeleteEverything")


REQUIRE_REGISTRY = "SPARK_PULSE_REQUIRE_HELPER_REGISTRY"


def _helper_build_prerequisites_missing() -> str:
    """What the helper's build script needs and this machine lacks, or ''."""
    if not shutil.which("cargo"):
        return "there is no cargo"
    protoc = shutil.which("protoc")
    if not protoc:
        return "there is no protoc"
    roots = [Path(protoc).resolve().parent.parent / "include"] + [
        Path(p) for p in ("/usr/include", "/usr/local/include", "/opt/homebrew/include")
    ]
    if not any((r / "google/protobuf/descriptor.proto").exists() for r in roots):
        return "protoc has no google/protobuf/descriptor.proto beside it"
    return ""


def test_the_rust_registry_agrees_with_the_python_one(tmp_path):
    """``list-actions --json`` is the Rust registry, generated from the same
    proto; compare it declaration by declaration."""
    missing = _helper_build_prerequisites_missing()
    if missing:
        if os.environ.get(REQUIRE_REGISTRY):
            pytest.fail(f"{REQUIRE_REGISTRY} is set but {missing}")
        pytest.skip(missing)
    result = subprocess.run(
        ["cargo", "run", "--quiet", "--", "list-actions", "--json"],
        cwd=REPO / "helper",
        # Not helper/target in the tree.
        env={**os.environ, "CARGO_TARGET_DIR": str(tmp_path / "target")},
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    rust = {row["name"]: row for row in json.loads(result.stdout)}
    python = {a.name: a for a in helper_registry.actions()}
    assert rust.keys() == python.keys()
    for name, decl in python.items():
        row = rust[name]
        assert row["capability"] == decl.capability, name
        assert row["unit"] == decl.unit, name
        assert tuple(row["capabilities"]) == decl.capabilities, name
        assert tuple(row["write_paths"]) == decl.write_paths, name
        assert row["disruptive"] == decl.disruptive, name
