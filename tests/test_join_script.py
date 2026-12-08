"""The join installer script, run against a fake control plane (#311).

The script is POSIX sh and runs as a user on a node nobody here has seen, so it
is tested the way it is used: executed, against a real HTTP server it fetches
from, with a stand-in agent binary that records what it was handed. What these
tests hold:

* a tampered script or a tampered bundle stops before anything fetched runs;
* the token reaches the agent only through a 0600 file, never an argument, and
  never the web port (the server logs every request it sees and the token is
  searched for in all of it);
* the unit the script writes is the SSH installer's unit for the same user.
"""

from __future__ import annotations

import os
import platform
import shutil
import stat
import socket
import subprocess
import tempfile
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from pathlib import Path

import pytest

from spark_pulse.agent import bootstrap, join
from spark_pulse.agent.bundle import build_bundle, target_for_machine
from spark_pulse.agent.bootstrap_probe import NodeCapabilities

pytestmark = pytest.mark.skipif(
    os.name != "posix" or shutil.which("sh") is None, reason="needs a POSIX shell"
)

SECRET = "s3cr3t-join-value"
PIN = "cGluLW9mLXRoZS1jYQ=="
TOKEN = join.format_token(PIN, SECRET)

#: Stands in for the agent: answers --help, and records what it was given.
FAKE_AGENT = """#!/bin/sh
if [ "$1" = "--help" ]; then exit 0; fi
if [ "$1" = "--check-identity" ]; then echo "${CHECK_STANDING:-accepted}"; exit 0; fi
if [ -n "${ENROL_FAIL:-}" ]; then echo "enrolment refused" >&2; exit 1; fi
: "${AGENT_RECORD:?}"
printf '%s\\n' "$@" > "$AGENT_RECORD/args"
DIR=
while [ $# -gt 0 ]; do
    if [ "$1" = "--dir" ]; then DIR=$2; fi
    if [ "$1" = "--token-file" ]; then
        cat "$2" > "$AGENT_RECORD/token"
        stat_mode=$(ls -l "$2" | cut -c1-10)
        printf '%s' "$stat_mode" > "$AGENT_RECORD/token-mode"
    fi
    shift
done
if [ -n "${DIR:-}" ]; then
    mkdir -p "$DIR"
    for f in identity.json node.crt node.key ca.pem; do echo x > "$DIR/$f"; done
fi
echo fake-node-id
"""


class FakeControlPlane:
    """The web port: serves the script and one bundle, logs everything."""

    def __init__(self, script: bytes, bundle: bytes, target: str):
        self.script = script
        self.bundle = bundle
        self.target = target
        self.seen: list[str] = []
        #: How many bundle requests answer 429 (Retry-After: 1) first.
        self.rationed = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.seen.append(f"{self.requestline}\n{self.headers}")
                if outer.rationed and self.path.startswith("/agent/bundle"):
                    outer.rationed -= 1
                    self.send_response(429)
                    self.send_header("Retry-After", "1")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                parsed = urlsplit(self.path)
                if parsed.path == "/agent/install.sh":
                    body = outer.script
                elif parsed.path == "/agent/bundle" and outer.target in parsed.query:
                    body = outer.bundle
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                outer.seen.append(
                    f"{self.requestline}\n{self.headers}\n{self.rfile.read(length)!r}"
                )
                self.send_error(405)

            def log_message(self, *args):  # noqa: D102 - quiet
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def target():
    found = target_for_machine(platform.machine())
    if not found:
        pytest.skip(f"no agent target for {platform.machine()}")
    return found


@pytest.fixture
def sandbox(tmp_path, target):
    """A home, a PATH with fake systemctl/loginctl (and sha256sum on a Mac)."""
    home = tmp_path / "home"
    home.mkdir()
    shims = tmp_path / "shims"
    shims.mkdir()
    calls = tmp_path / "systemctl.log"
    for name in ("systemctl", "loginctl"):
        path = shims / name
        path.write_text(
            f'#!/bin/sh\necho "{name} $*" >> "{calls}"\n'
            '[ -n "${FAIL_SYSTEMCTL:-}" ] && [ "$2" = "restart" ] && exit 1\n'
            "exit 0\n"
        )
        path.chmod(0o755)
    # The passwd database says where the account lives (a Mac has no getent).
    getent = shims / "getent"
    getent.write_text(f'#!/bin/sh\necho "$2:x:1000:1000::{home}:/bin/sh"\n')
    getent.chmod(0o755)
    if sys.platform == "darwin":
        # macOS ships a sha256sum without -c; a Linux node has GNU's.
        path = shims / "sha256sum"
        path.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-c" ]; then\n'
            "  read -r want file\n"
            '  got=$(shasum -a 256 "$file" | cut -d" " -f1)\n'
            '  [ "$want" = "$got" ] && exit 0\n'
            '  echo "$file: FAILED" >&2; exit 1\n'
            "fi\n"
            'exec shasum -a 256 "$@"\n'
        )
        path.chmod(0o755)
    record = tmp_path / "record"
    record.mkdir()
    agent = tmp_path / "fake-agent"
    agent.write_text(FAKE_AGENT)
    agent.chmod(0o755)
    bundle = build_bundle(target=target, binary=agent)
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}",
        "AGENT_RECORD": str(record),
    }
    # The user's systemd bus, which the script waits for after lingering.
    # (A short path: a unix socket's name is limited to about 100 bytes.)
    runtime = Path(tempfile.mkdtemp(prefix="sp", dir="/tmp"))
    bus = socket.socket(socket.AF_UNIX)
    bus.bind(str(runtime / "bus"))
    env["XDG_RUNTIME_DIR"] = str(runtime)
    return {
        "home": home,
        "record": record,
        "calls": calls,
        "bundle": bundle,
        "env": env,
        "bus": bus,
        "tmp": tmp_path,
    }


def command_for(server, bundle, target, *, token=TOKEN, bundles=None):
    return join.join_command(
        web_url=server.url,
        token=token,
        control="10.0.0.1:8110,10.0.0.2:8110",
        enroll_targets="10.0.0.1:8111",
        ca_pin=PIN,
        bundles={target: bundle.digest} if bundles is None else bundles,
    )


def run(command, sandbox):
    return subprocess.run(
        ["sh", "-c", command],
        cwd=sandbox["tmp"],
        env=sandbox["env"],
        capture_output=True,
        text=True,
        timeout=120,
    )


def serve(sandbox, target, script=None, bundle=None):
    return FakeControlPlane(
        script if script is not None else join.script_bytes(),
        bundle if bundle is not None else sandbox["bundle"].data,
        target,
    )


def test_a_correct_join_enrols_and_starts_the_unit(sandbox, target):
    server = serve(sandbox, target)
    try:
        result = run(command_for(server, sandbox["bundle"], target), sandbox)
    finally:
        server.close()
    assert result.returncode == 0, result.stdout + result.stderr

    record = sandbox["record"]
    args = (record / "args").read_text().split("\n")
    assert "--enroll-only" in args
    assert args[args.index("--pin") + 1] == PIN
    assert args[args.index("--enroll-target") + 1] == "10.0.0.1:8111"
    assert args[args.index("--control") + 1] == "10.0.0.1:8110,10.0.0.2:8110"
    # The token is handed over in a 0600 file and in no argument.
    assert (record / "token").read_text().strip() == TOKEN
    assert (record / "token-mode").read_text().startswith("-rw-------")
    assert not any(SECRET in a for a in args)
    # And never on the web port: not in a URL, a header or a body.
    assert server.seen
    assert not any(SECRET in line for line in server.seen)
    assert "/agent/bundle?platform=" + target in server.seen[1]

    # The unit is the SSH installer's unit for the same user.
    user = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    uid = os.getuid()
    home = str(sandbox["home"])
    unit = (
        sandbox["home"] / ".config/systemd/user/spark-pulse-agent.service"
    ).read_text()
    caps = NodeCapabilities(user=user, uid=uid, home=home)
    assert unit == bootstrap.render_unit(
        bootstrap.paths_for("user", caps), "10.0.0.1:8110,10.0.0.2:8110"
    )
    calls = sandbox["calls"].read_text()
    assert "enable spark-pulse-agent.service" in calls
    assert "restart spark-pulse-agent.service" in calls
    current = sandbox["home"] / ".local/share/spark-pulse/agent/current"
    assert (current / "bin/spark-pulse-agent").is_file()


def test_a_tampered_script_stops_before_anything_runs(sandbox, target):
    marker = sandbox["tmp"] / "pwned"
    tampered = join.script_bytes() + f"\ntouch {marker}\n".encode()
    server = serve(sandbox, target, script=tampered)
    try:
        result = run(command_for(server, sandbox["bundle"], target), sandbox)
    finally:
        server.close()
    assert result.returncode != 0
    assert not marker.exists()
    # It never got as far as the bundle, and the agent never ran.
    assert not any("/agent/bundle" in line for line in server.seen)
    assert not (sandbox["record"] / "args").exists()


def test_a_tampered_bundle_is_not_unpacked_or_run(sandbox, target):
    server = serve(sandbox, target, bundle=sandbox["bundle"].data + b"tampered")
    try:
        result = run(command_for(server, sandbox["bundle"], target), sandbox)
    finally:
        server.close()
    assert result.returncode != 0
    assert "does not match" in result.stderr
    assert not (sandbox["record"] / "args").exists()
    assert not (sandbox["home"] / ".local/share/spark-pulse/agent").exists()
    assert not (sandbox["home"] / ".config/systemd/user").exists()


def test_a_platform_the_command_has_no_hash_for_is_refused(sandbox, target):
    server = serve(sandbox, target)
    try:
        command = command_for(
            server,
            sandbox["bundle"],
            target,
            bundles={"some-other-target": "0" * 64},
        )
        result = run(command, sandbox)
    finally:
        server.close()
    assert result.returncode != 0
    assert "unpinned" in result.stderr
    assert not (sandbox["record"] / "args").exists()


def test_a_command_with_no_bundle_hash_at_all_is_refused(sandbox, target):
    server = serve(sandbox, target)
    try:
        result = run(
            command_for(server, sandbox["bundle"], target, bundles={}), sandbox
        )
    finally:
        server.close()
    assert result.returncode != 0
    assert "--bundle-sha256" in result.stderr


def test_there_is_no_way_to_skip_the_pin(sandbox, target):
    server = serve(sandbox, target)
    try:
        command = command_for(server, sandbox["bundle"], target)
        command = command.replace(f" --pin {PIN}", "")
        result = run(command, sandbox)
    finally:
        server.close()
    assert result.returncode != 0
    assert "--pin" in result.stderr
    assert not (sandbox["record"] / "args").exists()


def test_the_token_is_never_taken_from_an_argument(sandbox):
    script = sandbox["tmp"] / "install.sh"
    script.write_bytes(join.script_bytes())
    result = subprocess.run(
        ["sh", str(script), "--token", SECRET],
        env=sandbox["env"],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "never from an argument" in result.stderr


def test_the_token_in_the_command_rides_the_environment_not_an_argument(
    sandbox, target
):
    server = serve(sandbox, target)
    try:
        command = command_for(server, sandbox["bundle"], target)
    finally:
        server.close()
    assert f"SPARK_PULSE_JOIN_TOKEN={TOKEN} sh " in command
    assert "--token" not in command
    assert join.script_sha256() in command
    assert sandbox["bundle"].digest in command


def test_the_script_is_clean_under_shellcheck():
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("shellcheck is not installed (CI runs it)")
    result = subprocess.run(
        [shellcheck, "-s", "sh", str(join.INSTALL_SCRIPT)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout


def test_the_script_is_executable_posix_sh():
    mode = join.INSTALL_SCRIPT.stat().st_mode
    assert mode & stat.S_IXUSR
    assert join.script_bytes().startswith(b"#!/bin/sh\n")


def test_a_rerun_after_a_failed_step_finishes_without_enrolling_again(sandbox, target):
    """Enrolment succeeded, ``systemctl restart`` did not: the token is spent,
    the identity is kept, and running the same command again completes the
    install instead of failing on the spent token."""
    server = serve(sandbox, target)
    try:
        command = command_for(server, sandbox["bundle"], target)
        failing = {**sandbox, "env": {**sandbox["env"], "FAIL_SYSTEMCTL": "1"}}
        first = run(command, failing)
        assert first.returncode != 0
        assert (sandbox["record"] / "args").exists()
        (sandbox["record"] / "args").unlink()

        second = run(command, sandbox)
    finally:
        server.close()
    assert second.returncode == 0, second.stdout + second.stderr
    assert "already enrolled" in second.stdout
    # The agent was not asked to enrol again.
    assert not (sandbox["record"] / "args").exists()
    assert "restart spark-pulse-agent.service" in sandbox["calls"].read_text()


def test_an_enrolment_failure_does_not_blame_the_token(sandbox, target):
    server = serve(sandbox, target)
    try:
        agent = sandbox["tmp"] / "fake-agent"
        agent.write_text(
            '#!/bin/sh\n[ "$1" = --help ] && exit 0\necho boom >&2\nexit 1\n'
        )
        broken = build_bundle(target=target, binary=agent)
        server.bundle = broken.data
        result = run(command_for(server, broken, target), sandbox)
    finally:
        server.close()
    assert result.returncode != 0
    assert "could not enrol" in result.stderr
    assert "token" not in result.stderr.split("could not enrol")[1].lower()


def test_the_helper_option_installs_what_install_helper_installs(sandbox, target):
    """``--helper`` runs the helper steps through sudo; here sudo is a stub that
    records the commands and the staged unit text."""
    shims = sandbox["tmp"] / "shims"
    log = sandbox["tmp"] / "sudo.log"
    sudo = shims / "sudo"
    sudo.write_text(
        f'#!/bin/sh\necho "$*" >> "{log}"\n'
        'for a in "$@"; do case "$a" in */helper/*) cat "$a" >> '
        f'"{log}.files";; esac; done\nexit 0\n'
    )
    sudo.chmod(0o755)
    helper = sandbox["tmp"] / "fake-helper"
    helper.write_bytes(b"helper-bytes")
    bundle = build_bundle(
        target=target, binary=sandbox["tmp"] / "fake-agent", helper=helper
    )
    server = serve(sandbox, target, bundle=bundle.data)
    try:
        command = command_for(server, bundle, target) + " --helper"
        result = run(command, sandbox)
    finally:
        server.close()
    assert result.returncode == 0, result.stdout + result.stderr
    commands = log.read_text()
    assert "install -m 0755 -o root -g root" in commands
    assert "spark-pulse-helper-" in commands
    assert (
        "systemctl enable --now spark-pulse-actions.socket "
        "spark-pulse-caches.socket spark-pulse-helper.socket"
    ) in commands
    assert "/etc/systemd/system/spark-pulse-caches.service" in commands
    files = Path(str(log) + ".files").read_text()
    assert f"agent_uid = {os.getuid()}" in files
    assert "SPARKPULSE_AGENT" not in files and "4294967294" not in files


def test_an_identity_for_another_control_plane_is_not_reused(sandbox, target):
    """A node enrolled elsewhere is told so, and the directory to remove is named."""
    server = serve(sandbox, target)
    try:
        command = command_for(server, sandbox["bundle"], target)
        first = run(command, sandbox)
        assert first.returncode == 0, first.stdout + first.stderr
        identity = next(sandbox["home"].rglob("identity.json"))
        identity.write_text('{"node_id": "abc", "trust_bundle_pin": "a-different-pin"}')
        second = run(command, sandbox)
    finally:
        server.close()
    assert second.returncode != 0
    assert "another control plane" in second.stderr
    assert str(identity.parent) in second.stderr


@pytest.mark.parametrize("standing", ["denied", "unknown"])
def test_a_node_the_control_plane_no_longer_accepts_enrols_again(
    sandbox, target, standing
):
    """Deny (or remove) then rejoin with a new command: the held identity is
    moved aside as ``.bak`` and the new token enrols the node."""
    server = serve(sandbox, target)
    try:
        command = command_for(server, sandbox["bundle"], target)
        first = run(command, sandbox)
        assert first.returncode == 0, first.stdout + first.stderr
        (sandbox["record"] / "args").unlink()
        refused = {**sandbox, "env": {**sandbox["env"], "CHECK_STANDING": standing}}
        second = run(command, refused)
    finally:
        server.close()
    assert second.returncode == 0, second.stdout + second.stderr
    assert (sandbox["record"] / "args").exists(), "the node must enrol again"
    backups = list(sandbox["home"].rglob("agent-identity.*.bak"))
    assert len(backups) == 1


@pytest.mark.parametrize("standing", ["accepted", "awaiting"])
def test_an_identity_that_is_accepted_or_awaiting_is_kept(sandbox, target, standing):
    server = serve(sandbox, target)
    try:
        command = command_for(server, sandbox["bundle"], target)
        assert run(command, sandbox).returncode == 0
        (sandbox["record"] / "args").unlink()
        kept = {**sandbox, "env": {**sandbox["env"], "CHECK_STANDING": standing}}
        second = run(command, kept)
    finally:
        server.close()
    assert second.returncode == 0, second.stdout + second.stderr
    assert not (sandbox["record"] / "args").exists()
    assert not list(sandbox["home"].rglob("*.bak"))


def test_a_control_plane_that_cannot_be_asked_leaves_everything_alone(sandbox, target):
    server = serve(sandbox, target)
    try:
        command = command_for(server, sandbox["bundle"], target)
        assert run(command, sandbox).returncode == 0
        (sandbox["record"] / "args").unlink()
        quiet = {**sandbox, "env": {**sandbox["env"], "CHECK_STANDING": "unreachable"}}
        second = run(command, quiet)
    finally:
        server.close()
    assert second.returncode != 0
    assert "run the same command again" in second.stderr
    assert not list(sandbox["home"].rglob("*.bak"))
    assert not (sandbox["record"] / "args").exists()


def test_nothing_is_installed_or_repointed_before_enrolment_works(sandbox, target):
    """A pin mismatch (or a failed enrolment) leaves ``current`` untouched."""
    server = serve(sandbox, target)
    try:
        command = command_for(server, sandbox["bundle"], target)
        assert run(command, sandbox).returncode == 0
        current = next(sandbox["home"].rglob("current"))
        before = os.readlink(current)
        identity = next(sandbox["home"].rglob("identity.json"))
        identity.write_text('{"node_id": "abc", "trust_bundle_pin": "other"}')
        second = run(command, sandbox)
    finally:
        server.close()
    assert second.returncode != 0
    assert os.readlink(current) == before


def test_a_user_session_that_never_comes_up_says_to_run_it_again(sandbox, target):
    server = serve(sandbox, target)
    try:
        (Path(sandbox["env"]["XDG_RUNTIME_DIR"]) / "bus").unlink()
        short = {**sandbox, "env": {**sandbox["env"], "SPARK_PULSE_JOIN_BUS_WAIT": "1"}}
        result = run(command_for(server, sandbox["bundle"], target), short)
    finally:
        server.close()
    assert result.returncode != 0
    assert "run the same command again" in result.stderr


def test_the_joined_release_is_laid_out_as_the_ssh_installer_lays_it(sandbox, target):
    """The whole bundle is extracted into <root>/<version>-<digest12>, exactly
    what ``tar -xzf`` of the same bundle gives (the SSH bootstrap's unpack), and
    ``current`` points at it."""
    import io
    import tarfile

    server = serve(sandbox, target)
    try:
        result = run(command_for(server, sandbox["bundle"], target), sandbox)
    finally:
        server.close()
    assert result.returncode == 0, result.stdout + result.stderr
    current = next(sandbox["home"].rglob("current"))
    assert os.readlink(current) == sandbox["bundle"].name
    joined = current.parent / sandbox["bundle"].name

    expected = sandbox["tmp"] / "ssh-layout"
    expected.mkdir()
    with tarfile.open(fileobj=io.BytesIO(sandbox["bundle"].data), mode="r:gz") as tar:
        tar.extractall(expected, filter="fully_trusted")

    def tree(root):
        return {
            str(p.relative_to(root)): (p.stat().st_mode & 0o777, p.read_bytes())
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }

    assert tree(joined) == tree(expected)
    assert "BUNDLE.json" in tree(joined)


def test_a_joined_install_is_laid_out_for_the_agents_own_helper_staging(
    sandbox, target, monkeypatch
):
    """``stage_own_bundle`` (agent/src/executor/selfupdate.rs) takes the release
    directory to be the exe's grandparent and wants BUNDLE.json and the helper
    with its .sig and .cert in it. Read from the Rust source, so a change there
    fails here, and checked over a joined install of a signed-helper bundle."""
    import json
    import re

    from spark_pulse.agent import bundle as bundle_module

    source = (
        Path(__file__).parent.parent / "agent/src/executor/selfupdate.rs"
    ).read_text()
    wanted = re.findall(r'\("(bin/[a-z.-]+)", "[a-z.-]+"\)', source)
    assert sorted(wanted) == [
        "bin/spark-pulse-helper",
        "bin/spark-pulse-helper.cert",
        "bin/spark-pulse-helper.sig",
    ]
    assert 'bundle.join("BUNDLE.json")' in source
    assert "exe.parent().and_then(|bin| bin.parent())" in source

    packaged = sandbox["tmp"] / "packaged"
    packaged.mkdir()
    monkeypatch.setattr(bundle_module, "binary_dir", lambda: packaged)
    monkeypatch.setattr(bundle_module, "_DIGESTS", None)
    monkeypatch.setattr(bundle_module, "_HELPER_DIGESTS", None)
    (packaged / f"spark-pulse-agent-{target}").write_text(FAKE_AGENT)
    base = packaged / "spark-pulse-helper-aarch64-unknown-linux-gnu"
    if target.startswith("x86_64"):
        base = packaged / "spark-pulse-helper-x86_64-unknown-linux-gnu"
    base.write_bytes(b"helper")
    Path(f"{base}.sig").write_bytes(b"S" * 64)
    Path(f"{base}.cert").write_bytes(b"C" * 100)
    Path(f"{base}.version").write_text("1.2.3")
    bundle = build_bundle(target=target)

    server = serve(sandbox, target, bundle=bundle.data)
    try:
        result = run(command_for(server, bundle, target), sandbox)
    finally:
        server.close()
    assert result.returncode == 0, result.stdout + result.stderr

    exe = next(sandbox["home"].rglob("bin/spark-pulse-agent"))
    release = exe.parent.parent
    assert release.name == bundle.name
    for relative in wanted:
        assert (release / relative).is_file(), relative
    recorded = json.loads((release / "BUNDLE.json").read_text())
    assert recorded["helper_version"] and recorded["helper_target"]
    assert recorded["helper_protocol"] > 0


def test_helper_needs_sudo_and_stops_before_the_token_is_spent(sandbox, target):
    flag = "--helper"
    shims = sandbox["tmp"] / "shims"
    sudo = shims / "sudo"
    sudo.write_text("#!/bin/sh\nexit 1\n")
    sudo.chmod(0o755)
    server = serve(sandbox, target)
    try:
        result = run(
            command_for(server, sandbox["bundle"], target) + f" {flag}", sandbox
        )
    finally:
        server.close()
    assert result.returncode != 0
    assert "sudo" in result.stderr and "nothing was enrolled" in result.stderr
    assert not (sandbox["record"] / "args").exists(), "the token must not be spent"


def test_an_already_enrolled_node_is_told_the_new_token_was_not_used(sandbox, target):
    server = serve(sandbox, target)
    try:
        command = command_for(server, sandbox["bundle"], target)
        assert run(command, sandbox).returncode == 0
        second = run(command, sandbox)
    finally:
        server.close()
    assert "new token was not used" in second.stdout


def test_a_home_the_account_does_not_own_is_refused_before_anything_is_spent(
    sandbox, target
):
    other = sandbox["tmp"] / "elsewhere"
    other.mkdir()
    sandbox["env"]["HOME"] = str(other)
    server = serve(sandbox, target)
    try:
        result = run(command_for(server, sandbox["bundle"], target), sandbox)
    finally:
        server.close()
    assert result.returncode != 0
    assert "is not" in result.stderr and "home" in result.stderr
    assert not (sandbox["record"] / "args").exists()


def test_sudoers_without_usable_sudo_warns_and_carries_on(sandbox, target):
    sudo = sandbox["tmp"] / "shims" / "sudo"
    sudo.write_text("#!/bin/sh\nexit 1\n")
    sudo.chmod(0o755)
    server = serve(sandbox, target)
    try:
        result = run(
            command_for(server, sandbox["bundle"], target) + " --sudoers", sandbox
        )
    finally:
        server.close()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "skipping the sudoers drop-ins" in result.stdout + result.stderr
    assert (sandbox["record"] / "args").exists(), "the node still enrols"


@pytest.mark.parametrize("standing", ["denied", "unknown", "expired", "none"])
def test_a_refused_enrolment_gives_the_old_identity_back(sandbox, target, standing):
    server = serve(sandbox, target)
    try:
        command = command_for(server, sandbox["bundle"], target)
        assert run(command, sandbox).returncode == 0
        identity = next(sandbox["home"].rglob("identity.json")).parent
        (identity / "identity.json").write_text("the old identity")
        env = {**sandbox["env"], "CHECK_STANDING": standing, "ENROL_FAIL": "1"}
        second = run(command, {**sandbox, "env": env})
    finally:
        server.close()
    assert second.returncode != 0
    assert (identity / "identity.json").read_text() == "the old identity"
    assert not list(sandbox["home"].rglob("*.bak")), "nothing is left moved aside"


def test_a_rationed_bundle_download_is_retried_after_the_wait(sandbox, target):
    server = serve(sandbox, target)
    server.rationed = 2
    try:
        result = run(command_for(server, sandbox["bundle"], target), sandbox)
    finally:
        server.close()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "asked us to wait" in result.stdout + result.stderr


def test_a_download_that_stays_rationed_gives_up_after_three_waits(sandbox, target):
    server = serve(sandbox, target)
    server.rationed = 99
    try:
        result = run(command_for(server, sandbox["bundle"], target), sandbox)
    finally:
        server.close()
    assert result.returncode != 0
    assert "rationing" in result.stderr
    assert not (sandbox["record"] / "args").exists()


def test_an_odd_group_name_is_refused(sandbox, target):
    shim = sandbox["tmp"] / "shims" / "id"
    shim.write_text(
        '#!/bin/sh\ncase "$1" in -gn) echo "bad group";; *) exec /usr/bin/id "$@";; esac\n'
    )
    shim.chmod(0o755)
    server = serve(sandbox, target)
    try:
        result = run(command_for(server, sandbox["bundle"], target), sandbox)
    finally:
        server.close()
    assert result.returncode != 0
    assert "group name" in result.stderr
    assert not (sandbox["record"] / "args").exists()


def test_the_already_enrolled_message_says_the_new_token_is_still_live(sandbox, target):
    server = serve(sandbox, target)
    try:
        command = command_for(server, sandbox["bundle"], target)
        assert run(command, sandbox).returncode == 0
        second = run(command, sandbox)
    finally:
        server.close()
    assert "still live" in second.stdout + second.stderr


def test_the_bundle_carries_the_unsigned_update_switch_in_its_helper_template(
    sandbox, target
):
    """#356: the join script writes helper.toml from the bundle's template, so the
    switch has to be in it, `true`."""
    import io
    import tarfile

    helper = sandbox["tmp"] / "fake-helper"
    helper.write_bytes(b"helper-bytes")
    bundle = build_bundle(
        target=target, binary=sandbox["tmp"] / "fake-agent", helper=helper
    )
    with tarfile.open(fileobj=io.BytesIO(bundle.data), mode="r:gz") as tar:
        template = tar.extractfile("helper/helper.toml.in").read().decode()
    assert "allow_unsigned_updates = true\n" in template
    assert template == bootstrap.render_helper_templates()["helper.toml"]


def _keep_switch(
    tmp_path,
    existing,
    rendered="agent_uid = 7\nallow_unsigned_updates = true\n",
    unreadable=False,
    private=False,
):
    """Run install.sh's `keep_helper_switch` alone against a node's file."""
    import re

    script = (Path(bootstrap.__file__).parent / "install.sh").read_text()
    function = re.search(r"    keep_helper_switch\(\) \{\n.*?\n    \}\n", script, re.S)
    assert function
    conf = tmp_path / "node.toml"
    if unreadable:
        conf.mkdir()  # exists, and `cat` cannot read it
    elif existing is not None:
        conf.write_text(existing)
        if private:
            Path(f"{conf}.real").write_text(existing)  # what `sudo cat` reads
            conf.chmod(0o000)  # the operator cannot read it; `sudo` can
    work = tmp_path / "helper.toml"
    work.write_text(rendered)
    harness = tmp_path / "harness.sh"
    harness.write_text(
        'set -eu\ndie() { echo "$*" >&2; exit 1; }\n'
        # A stand-in for sudo that can read a file the operator cannot.
        + 'sudo() { if [ "$1" = cat ] && [ -e "$2.real" ]; then cat "$2.real"; else "$@"; fi; }\n'
        + function.group(0)
        + f'keep_helper_switch "{conf}" "{work}"\n'
    )
    done = subprocess.run(["bash", str(harness)], capture_output=True, text=True)
    return done, work.read_text()


@pytest.mark.parametrize(
    "line",
    [
        "allow_unsigned_updates = false",
        "allow_unsigned_updates=false",
        "  allow_unsigned_updates   =   false   # root said so",
    ],
)
def test_a_reinstall_by_the_join_script_keeps_an_explicit_false(tmp_path, line):
    done, text = _keep_switch(tmp_path, f"agent_uid = 7\n{line}\n")
    assert done.returncode == 0, done.stderr
    assert "allow_unsigned_updates = false" in text and "true" not in text


@pytest.mark.parametrize(
    "existing",
    [None, "agent_uid = 7\n", "agent_uid = 7\nallow_unsigned_updates = true\n"],
)
def test_a_join_without_an_explicit_false_writes_true(tmp_path, existing):
    done, text = _keep_switch(tmp_path, existing)
    assert done.returncode == 0, done.stderr
    assert "allow_unsigned_updates = true" in text


def test_an_unparseable_switch_or_an_unreadable_file_stops_the_join(tmp_path):
    (tmp_path / "u").mkdir()
    done, text = _keep_switch(tmp_path, "allow_unsigned_updates = nope\n")
    assert done.returncode != 0 and "neither true nor false" in done.stderr
    assert "true" in text  # nothing was rewritten to anything else
    done, _ = _keep_switch(tmp_path / "u", None, unreadable=True)
    assert done.returncode != 0 and "cannot read" in done.stderr


def test_a_file_the_operator_cannot_read_is_read_through_sudo(tmp_path):
    """A 0600 helper.toml (or an untraversable /etc/spark-pulse) must neither
    flip an explicit `false` to `true` nor abort the join."""
    done, text = _keep_switch(
        tmp_path, "agent_uid = 7\nallow_unsigned_updates = false\n", private=True
    )
    assert done.returncode == 0, done.stderr
    assert "allow_unsigned_updates = false" in text
    script = (Path(bootstrap.__file__).parent / "install.sh").read_text()
    assert "sudo cat" in script and "sudo test -e" in script
