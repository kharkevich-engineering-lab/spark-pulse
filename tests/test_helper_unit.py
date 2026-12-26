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
    render_helper_config,
    render_helper_units,
)

HOME = "/home/spark"
SERVE = "spark-pulse-helper.service"
ACTIONS = "spark-pulse-actions.service"
CACHES = "spark-pulse-caches.service"
REPO = Path(__file__).resolve().parent.parent


def all_units() -> dict[str, str]:
    return render_helper_units(1000, "spark", HOME)


def units() -> dict[str, str]:
    """The services."""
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
        "spark-pulse-caches.service",
        "spark-pulse-caches.socket",
        "spark-pulse-helper.service",
        "spark-pulse-helper.socket",
    ]
    for name, path in (
        ("spark-pulse-helper.socket", "/run/spark-pulse-helper/helper.sock"),
        ("spark-pulse-actions.socket", "/run/spark-pulse-actions/actions.sock"),
        ("spark-pulse-caches.socket", "/run/spark-pulse-caches/caches.sock"),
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
        (CACHES, "spark-pulse-caches.socket"),
    ):
        runtime = directives(rendered[service], "RuntimeDirectory")[0]
        assert directives(rendered[socket], "ListenStream")[0].startswith(
            f"/run/{runtime}/"
        )
        assert directives(rendered[service], "RuntimeDirectoryPreserve") == ["yes"]
    # No socket unit holds a capability, and CAP_CHOWN is the `caches` unit's
    # alone: neither the unit that hosts the fabric and the self-update nor the
    # one that reads for the agent may chown (#265).
    assert "CAP_CHOWN" not in "".join(
        text for name, text in rendered.items() if name.endswith(".socket")
    )
    assert "CAP_CHOWN" not in rendered["spark-pulse-helper.service"]
    assert "CAP_CHOWN" not in rendered[ACTIONS]
    assert "CAP_FOWNER" not in rendered[ACTIONS]
    assert "CAP_CHOWN" in rendered[CACHES]


def test_restart_policies():
    assert directives(units()[SERVE], "Restart") == ["on-failure"]
    assert directives(units()[ACTIONS], "Restart") == ["always"]
    assert directives(units()[CACHES], "Restart") == ["always"]


def test_exec_start_names_the_subcommand():
    assert directives(units()[SERVE], "ExecStart")[0].endswith(" serve")
    assert directives(units()[ACTIONS], "ExecStart")[0].endswith(" actions")
    assert directives(units()[CACHES], "ExecStart")[0].endswith(" caches")


def declared_for(unit: str) -> list[helper_registry.ActionDecl]:
    return helper_registry.hosted_by(unit)


def test_capabilities_are_exactly_the_union_the_hosted_actions_declare():
    for name, unit in ((SERVE, "SERVE"), (ACTIONS, "ACTIONS"), (CACHES, "CACHES")):
        want = {c for a in declared_for(unit) for c in a.capabilities}
        for key in ("CapabilityBoundingSet", "AmbientCapabilities"):
            (value,) = directives(units()[name], key)
            assert set(value.split()) == want, (name, key)
    # `serve` holds the eBPF set `PollEvents` declares (#255): load and attach
    # a program, and read tracefs; `actions` holds only what UpdateHelper (#302) needs to read the agent's
    # stage; the cache repair's three are the `caches` unit's alone (#265).
    assert directives(units()[SERVE], "CapabilityBoundingSet") == [
        "CAP_BPF CAP_DAC_READ_SEARCH CAP_PERFMON"
    ]
    assert directives(units()[ACTIONS], "CapabilityBoundingSet") == [
        "CAP_DAC_READ_SEARCH"
    ]
    assert directives(units()[CACHES], "CapabilityBoundingSet") == [
        "CAP_CHOWN CAP_DAC_READ_SEARCH CAP_FOWNER"
    ]


def test_read_write_paths_are_exactly_the_union_the_actions_declare():
    want = {p for a in declared_for("ACTIONS") for p in a.write_paths}
    assert want == {
        "/proc/sys/vm/drop_caches",
        "/proc/sys/vm/compact_memory",
        "/var/lib/systemd/linger",
        "/etc/group",
        "/etc/group-",
        "/etc/gshadow",
        "/etc/gshadow-",
        "/etc/.pwd.lock",
        # MoveAsideBuildkitDb (#307).
        "/var/lib/docker",
        # SetTuning and SetConsequentialTuning (#308): unit symlinks and the
        # default target, the sysctl drop-in, and the live knob.
        "/etc/systemd/system",
        "/etc/sysctl.d",
        "/proc/sys/vm",
        # SetKernelCmdlineSnippet (#267): the GRUB drop-in directory, and
        # /boot/grub where update-grub writes the regenerated config.
        "/etc/default/grub.d",
        "/boot/grub",
        # UpdateHelper (#302): the installed binaries, the version file and
        # the min_serial state.
        "/usr/local/lib/spark-pulse",
        "/etc/spark-pulse",
    }
    got = {
        p.removeprefix("-")
        for p in directives(units()[ACTIONS], "ReadWritePaths")
        + directives(units()[ACTIONS], "BindPaths")
    }
    assert got == {p.replace("~", HOME) for p in want}
    assert directives(units()[SERVE], "ReadWritePaths") == []
    # No home is visible to the actions unit at all.
    assert directives(units()[ACTIONS], "ProtectHome") == ["yes"]
    assert directives(units()[ACTIONS], "BindPaths") == []
    assert directives(units()[SERVE], "ProtectHome") == ["yes"]


def test_the_caches_unit_sees_only_the_agents_cache_directory():
    assert {p for a in declared_for("CACHES") for p in a.write_paths} == {"~/.cache"}
    # A write under the home hides every home but binds that path back in,
    # read-write: nothing else of any user's is readable.
    assert directives(units()[CACHES], "ProtectHome") == ["tmpfs"]
    assert directives(units()[CACHES], "BindPaths") == [f"-{HOME}/.cache"]
    assert directives(units()[CACHES], "ReadWritePaths") == []


def test_every_action_is_hosted_by_exactly_the_unit_that_holds_what_it_needs():
    """The unit file, the declarations and the registry agree: an action's
    capabilities are held by its unit and by no other."""
    holders: dict[str, set[str]] = {}
    for name, unit in ((SERVE, "SERVE"), (ACTIONS, "ACTIONS"), (CACHES, "CACHES")):
        (bounding,) = directives(units()[name], "CapabilityBoundingSet") or [""]
        for capability in bounding.split():
            holders.setdefault(capability, set()).add(unit)
    for decl in helper_registry.actions():
        for capability in decl.capabilities:
            assert decl.unit in holders[capability], decl.name
    # CAP_CHOWN and CAP_FOWNER belong to the cache repair's unit only.
    assert holders["CAP_CHOWN"] == {"CACHES"}
    assert holders["CAP_FOWNER"] == {"CACHES"}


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
    text = render_helper_units(1000, "spark", HOME)[ACTIONS]
    assert "BindPaths=-/home/spark/.cache/spark-pulse" in text.splitlines()
    assert directives(text, "ProtectHome") == ["tmpfs"]
    assert "CAP_CHOWN" in directives(text, "CapabilityBoundingSet")[0].split()


@pytest.mark.parametrize(
    "value",
    ["a\nExecStartPre=/bin/evil", "a\r\nb", "a\x00b", "a b", "a\tb", "a%h", "%n"],
)
def test_unsafe_characters_in_interpolated_values_are_refused(value):
    with pytest.raises(ValueError, match="whitespace"):
        render_helper_units(1000, "spark", "/" + value)
    with pytest.raises(ValueError):
        render_helper_units(1000, "spark", HOME, binary="/bin/" + value)
    with pytest.raises(BootstrapError):
        render_helper_units(1000, value, HOME)


def test_the_message_names_the_offending_value():
    with pytest.raises(ValueError, match=re.escape("'/home/a b'")):
        render_helper_units(1000, "spark", "/home/a b")


def test_every_declared_write_path_is_checked_too(monkeypatch):
    declaration = helper_registry.ActionDecl(
        name="Fake",
        field="fake",
        capability="action.fake",
        unit="ACTIONS",
        capabilities=(),
        write_paths=("~/has space",),
        disruptive=False,
    )
    real = helper_registry.actions()
    monkeypatch.setattr(helper_registry, "actions", lambda: real + [declaration])
    with pytest.raises(ValueError, match="has space"):
        render_helper_units(1000, "spark", HOME)


def test_a_relative_home_and_a_bad_uid_are_refused():
    with pytest.raises(BootstrapError):
        render_helper_units(1000, "spark", "home/spark")
    for bad in (-1, True, "1000"):
        with pytest.raises(BootstrapError):
            render_helper_units(bad, "spark", HOME)
        with pytest.raises(BootstrapError):
            render_helper_config(bad)


def test_the_config_and_the_units_come_from_one_uid():
    assert (
        render_helper_config(1234)
        == "agent_uid = 1234\nallow_unsigned_updates = true\n"
    )
    assert "uid 1234" in render_helper_units(1234, "spark", HOME)[SERVE]


def test_both_services_wait_for_the_config_and_do_not_restart_a_refusal():
    for name, text in units().items():
        assert directives(text, "ConditionPathExists") == [
            "/etc/spark-pulse/helper.toml"
        ], name
        assert directives(text, "RestartPreventExitStatus") == ["2"], name


def test_no_write_grant_beyond_the_declared_union():
    for name, text in units().items():
        for key in (
            "StateDirectory",
            "ConfigurationDirectory",
            "CacheDirectory",
            "LogsDirectory",
        ):
            assert directives(text, key) == [], (name, key)
    # The only directory a unit owns is its socket's runtime directory.
    assert directives(units()[ACTIONS], "RuntimeDirectory") == ["spark-pulse-actions"]
    assert directives(units()[SERVE], "RuntimeDirectory") == ["spark-pulse-helper"]
    declared = {
        p.replace("~", HOME) for a in declared_for("ACTIONS") for p in a.write_paths
    }
    granted = {
        p.removeprefix("-")
        for p in directives(units()[ACTIONS], "ReadWritePaths")
        + directives(units()[ACTIONS], "BindPaths")
    }
    assert granted == declared


def test_sandbox_properties_are_the_unit_without_its_run_directives():
    properties = helper_unit_properties(ACTIONS, HOME, 1000, "spark")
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
        assert decl.unit in (
            "SERVE",
            "ACTIONS",
            "CACHES",
            "UNIT_UNSPECIFIED",
        ), decl.name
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


def test_the_rust_registry_agrees_with_the_python_one(tmp_path_factory):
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
        # Not helper/target in the tree, and not under pytest's basetemp: a
        # debug build is ~225 MB and the suite measures its own temp (#339).
        # Beside the basetemp it is reused by every run that shares it.
        env={
            **os.environ,
            "CARGO_TARGET_DIR": str(
                tmp_path_factory.getbasetemp().parent / "spark-pulse-helper-target"
            ),
        },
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
        assert row["platform"] == decl.platform, name
