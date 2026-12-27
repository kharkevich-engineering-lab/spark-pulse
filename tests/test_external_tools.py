"""The argv the product builds, run by the tool it is built for.

Everywhere else these tools are faked, and a fake accepts whatever it is
given: a flag rsync spells differently, an option skopeo has never had, or a
listing format ``sudo`` does not print are found by an operator on a node. Each
test here takes the command the product *really* builds, or the text the tool
*really* prints, and runs the real tool on this machine. A tool that is not
installed skips; where the job installs it, ``SPARK_PULSE_REQUIRE_TOOLS=1``
turns the skip into a failure so a runner image that loses a tool cannot make
the test quietly stop testing anything.

``tar`` is covered where it is run: the agent's ``extract_bundle`` has a Rust
test that executes the real command (``agent/src/executor/selfupdate.rs``).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import subprocess

import pytest

from spark_pulse.agent import bootstrap_probe
from spark_pulse.agent.bootstrap_transport import RunResult


def _need(tool: str) -> str:
    found = shutil.which(tool)
    if found:
        return found
    if os.environ.get("SPARK_PULSE_REQUIRE_TOOLS"):
        pytest.fail(f"SPARK_PULSE_REQUIRE_TOOLS is set but {tool} is not on PATH")
    pytest.skip(f"{tool} is not installed here")


# ── rsync, over an ssh that is really this machine ─────────────────────────

#: Stands where ``ssh`` goes: skips ssh's own options and the host, then runs
#: what rsync asked the remote side to run, here. The argv rsync is given is the
#: product's own, and rsync parses all of it.
_SSH_SHIM = """#!/bin/sh
while [ $# -gt 0 ]; do
  case "$1" in
    -o|-i|-p|-F|-l|-J|-S|-E) shift 2 ;;
    -*) shift ;;
    *) break ;;
  esac
done
shift  # the host
exec sh -c "$*"
"""


def test_the_rsync_argv_copy_dir_builds_is_one_rsync_accepts(tmp_path, monkeypatch):
    _need("rsync")
    shim = tmp_path / "bin" / "ssh"
    shim.parent.mkdir()
    shim.write_text(_SSH_SHIM)
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")

    source = tmp_path / "src"
    (source / "blobs").mkdir(parents=True)
    (source / "blobs" / "a").write_bytes(b"weights")
    outside = tmp_path / "shared-store"
    outside.mkdir()
    (outside / "big").write_bytes(b"x" * 1000)
    (source / "snapshot").mkdir()
    # What --copy-unsafe-links is for: a link pointing outside the tree.
    (source / "snapshot" / "model").symlink_to(outside / "big")
    destination = tmp_path / "dst"

    from spark_pulse.tools.ssh import OpenSSHClient

    client = OpenSSHClient(user="", multiplex=False)
    client.copy_dir(str(source), "node-1", str(destination))

    assert (destination / "blobs" / "a").read_bytes() == b"weights"
    link = destination / "snapshot" / "model"
    assert link.read_bytes() == b"x" * 1000
    assert not link.is_symlink(), "the link outside the tree is sent as its target"


def test_the_ssh_options_are_ones_the_installed_ssh_parses():
    ssh = _need("ssh")
    from spark_pulse.tools.ssh import OpenSSHClient

    client = OpenSSHClient(user="", multiplex=False)
    # `ssh -G` prints the configuration it would use and exits: every -o is
    # parsed, none is connected. A misspelt option or value fails here.
    options = client._common_options()
    run = subprocess.run(
        [ssh, *options, "-G", "node-1"], capture_output=True, text=True, timeout=30
    )
    assert run.returncode == 0, run.stderr
    assert "hostname node-1" in run.stdout


# ── sudo -n -l, parsed from what sudo prints ───────────────────────────────


class _LocalSession:
    """A node session whose node is this machine."""

    async def run(self, command: str, timeout: int = 30, **_: object) -> RunResult:
        def execute() -> RunResult:
            proc = subprocess.run(
                command,
                shell=True,
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
            return RunResult(proc.returncode, proc.stdout, proc.stderr)

        return await asyncio.to_thread(execute)


@pytest.mark.skipif(
    not os.environ.get("CI") and not os.environ.get("SPARK_PULSE_REQUIRE_TOOLS"),
    reason="runs a real `sudo -n -l`; on CI, where the runner user has sudo",
)
async def test_the_sudo_probe_reads_what_a_real_sudo_prints():
    _need("sudo")
    caps = bootstrap_probe.NodeCapabilities(user=os.environ.get("USER", "runner"))
    result = await bootstrap_probe._probe_sudo(_LocalSession(), caps)

    assert result.present
    # The runner user has `(ALL) NOPASSWD: ALL`. Whatever the answer on another
    # machine, it is never the "no sudo" or "tty required" reading of a real,
    # working sudo, and the detail is not empty.
    assert not result.requiretty
    assert result.detail
    if os.environ.get("SPARK_PULSE_REQUIRE_TOOLS"):
        # The runner user is `(ALL) NOPASSWD: ALL`; elsewhere sudo may differ.
        assert result.permitted and result.passwordless_all, result


# ── skopeo ─────────────────────────────────────────────────────────────────


def test_the_skopeo_copy_argv_is_one_skopeo_accepts():
    from spark_pulse.tools.registry import CommandResult, SeedError, _copy_with_skopeo

    _need("skopeo")
    seen: list[list[str]] = []

    def runner(argv: list[str], timeout: int = 120) -> CommandResult:
        seen.append(argv)
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)

    # Nothing listens on port 1, so the copy cannot succeed. What matters is
    # *how* it fails: a flag skopeo does not know exits with its usage text,
    # while a well-formed copy gets as far as the connection.
    with pytest.raises(SeedError) as failure:
        _copy_with_skopeo(
            "127.0.0.1:1/spark-pulse/probe:t",
            "127.0.0.1:1/spark-pulse/probe:t",
            runner,
            60,
        )
    text = str(failure.value).lower()
    assert seen and seen[0][0] == "skopeo"
    assert "unknown flag" not in text and "usage:" not in text, text
    assert any(word in text for word in ("refused", "connect", "dial")), text
