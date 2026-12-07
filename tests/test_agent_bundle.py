"""The bundle: one static binary, addressed by its own content.

What this file used to assert is worth remembering, because it is the reason
the agent is not Python any more. The bundle was a tar of ``spark_pulse`` plus
every third-party module the agent imported, vendored *out of the control
plane's own environment* — and this suite happily passed while producing a
bundle that could not run anywhere but on a machine identical to the one that
built it. The tests were right about the tar and silent about the thing that
mattered.

So the assertions here are about the properties an installer depends on:
reproducibility (the digest names the directory), the layout the installer
unpacks into, and — the one the old design could not offer — that the payload
needs nothing on the node.
"""

from __future__ import annotations

import io
import json
import tarfile

import pytest

from spark_pulse.agent.bundle import (
    DEFAULT_TARGET,
    VERIFY_COMMAND,
    MissingAgentBinary,
    agent_binary,
    binary_dir,
    build_bundle,
    cached_bundle,
    host_binary,
    host_target,
    prune_cache,
    unpack_for_test,
)
from spark_pulse.version import __version__


def names(bundle) -> list[str]:
    with tarfile.open(fileobj=io.BytesIO(bundle.data), mode="r:gz") as tar:
        return sorted(tar.getnames())


def members(bundle) -> list[str]:
    """The agent, the helper and the manifest: not the join templates."""
    return [
        n for n in names(bundle) if not n.startswith(("sudoers/", "units/", "helper/"))
    ]


def manifest(bundle) -> dict:
    with tarfile.open(fileobj=io.BytesIO(bundle.data), mode="r:gz") as tar:
        return json.loads(tar.extractfile("BUNDLE.json").read())


def test_a_bundle_is_the_binary_a_manifest_and_the_join_templates(agent_bundle):
    """Nothing to interpret, nothing to import, nothing to match.

    The templates (#311) are text the join script fills in with a fixed
    ``sed``: the user unit and the three sudoers drop-ins ``--sudoers`` installs.
    """
    assert names(agent_bundle) == [
        "BUNDLE.json",
        "bin/spark-pulse-agent",
        "sudoers/memory.in",
        "sudoers/nmcli.in",
        "sudoers/tuning.in",
        "units/spark-pulse-agent.service.in",
    ]


def read_member(bundle, name: str) -> str:
    with tarfile.open(fileobj=io.BytesIO(bundle.data), mode="r:gz") as tar:
        return tar.extractfile(name).read().decode()


def test_the_unit_template_substituted_is_the_ssh_installers_unit(agent_bundle):
    """One text, two installers: the script's unit equals ``render_unit``."""
    from spark_pulse.agent import bootstrap
    from spark_pulse.agent.bootstrap_probe import NodeCapabilities

    template = read_member(agent_bundle, "units/spark-pulse-agent.service.in")
    # The user-scope unit names the home directory and the control target; it
    # carries no uid and no user name of its own.
    assert "@AGENT_HOME@" in template and "@CONTROL@" in template
    caps = NodeCapabilities(user="spark", uid=1001, home="/home/spark")
    expected = bootstrap.render_unit(
        bootstrap.paths_for("user", caps), "10.0.0.1:8110,10.0.0.2:8110"
    )
    assert (
        bootstrap.substitute_unit_template(
            template,
            user="spark",
            uid=1001,
            home="/home/spark",
            control="10.0.0.1:8110,10.0.0.2:8110",
        )
        == expected
    )


def test_the_sudoers_templates_are_the_renderers_output(agent_bundle):
    from spark_pulse.agent import bootstrap

    for kind, render in (
        ("nmcli", bootstrap.render_network_sudoers),
        ("tuning", bootstrap.render_tuning_sudoers),
        ("memory", bootstrap.render_memory_sudoers),
    ):
        template = read_member(agent_bundle, f"sudoers/{kind}.in")
        assert template.replace(bootstrap.SUDOERS_SENTINEL_USER, "spark") == render(
            "spark"
        )


def test_the_binary_is_executable_where_it_lands(agent_bundle, tmp_path):
    unpack_for_test(agent_bundle, tmp_path)
    binary = tmp_path / "bin" / "spark-pulse-agent"
    assert binary.is_file()
    # The installer runs `<bundle>/bin/spark-pulse-agent --help` immediately
    # after unpacking. A payload that arrives without its executable bit fails
    # that check for a reason nobody would guess from the message.
    assert binary.stat().st_mode & 0o111


def test_the_digest_names_the_directory_and_the_bytes_are_reproducible(
    agent_bundle, stand_in_agent_binary
):
    """Two builds of one version must not share a directory, and identical
    inputs must produce identical bytes — otherwise every install writes a new
    directory and the cache never hits."""
    first = agent_bundle
    second = build_bundle(target=first.target, binary=stand_in_agent_binary)
    assert first.data == second.data
    assert first.digest == second.digest
    assert first.name == f"{__version__}-{first.digest[:12]}"


def test_a_real_binary_bundles_with_its_digest_and_executable_bit(
    tmp_path, a_runnable_agent_binary
):
    """The one test that bundles the real agent: the stand-in covers layout,
    this covers the bytes a release actually ships."""
    import hashlib

    real = build_bundle(target=host_target(), binary=a_runnable_agent_binary)
    unpack_for_test(real, tmp_path)
    binary = tmp_path / "bin" / "spark-pulse-agent"
    assert binary.stat().st_mode & 0o111
    assert (
        manifest(real)["binary_sha256"]
        == hashlib.sha256(a_runnable_agent_binary.read_bytes()).hexdigest()
    )


def test_the_manifest_records_what_a_node_is_being_given(agent_bundle):
    recorded = manifest(agent_bundle)
    assert recorded["version"] == __version__
    assert recorded["target"] == agent_bundle.target
    assert recorded["binary_size"] == agent_bundle.binary_size > 0
    # The binary's own digest, separate from the bundle's: an operator
    # comparing what is on a node with what was built compares this.
    assert len(recorded["binary_sha256"]) == 64


def test_the_target_is_the_nodes_platform_not_the_control_planes():
    """The whole reason for the rewrite, stated as an assertion.

    What a bundle ships by default is aarch64 Linux — the *node's* platform —
    whatever the control plane happens to be. The Python bundle vendored the
    control plane's own extension modules, so a control plane that was not
    itself a Spark shipped objects that could not load, and nothing in the old
    suite noticed.

    Asserted on the constant rather than by building one, because building for
    a foreign target on a machine that is not it is a fifteen-minute emulated
    compile — and it is the *default* that carries the meaning.
    """
    assert DEFAULT_TARGET == "aarch64-unknown-linux-musl"
    assert "musl" in DEFAULT_TARGET, "the node must not depend on its own libc"


def test_a_missing_binary_is_refused_rather_than_worked_around(tmp_path):
    """There is no second way to put an agent on a node.

    An installer that appeared to work while shipping something unrunnable is
    worse than one that refuses, so the refusal names the command that builds
    one.
    """
    with pytest.raises(MissingAgentBinary) as caught:
        build_bundle(target="sparc64-unknown-nothing")
    assert "build-agent.sh" in str(caught.value)


def test_the_verify_command_is_what_the_installer_runs():
    assert VERIFY_COMMAND == "--help"


def test_the_cache_returns_the_same_bytes_or_nothing(tmp_path, stand_in_agent_binary):
    bundle = build_bundle(
        target=host_target(), binary=stand_in_agent_binary, cache_dir=tmp_path
    )
    assert cached_bundle(tmp_path, bundle.name) == bundle.data
    assert cached_bundle(tmp_path, "spark-pulse-agent-0.0.0-nothere") is None


def test_pruning_keeps_the_newest(tmp_path):
    for index in range(5):
        (tmp_path / f"spark-pulse-agent-1.0.{index}-abc.tar.gz").write_bytes(b"x")
    assert prune_cache(tmp_path, keep=2) == 3
    assert len(list(tmp_path.glob("*.tar.gz"))) == 2


def test_a_binary_is_located_by_triple_never_searched_for(a_runnable_agent_binary):
    """A bundle assembled from whatever happened to be on the path is the
    failure mode this design removed: the old one vendored the control plane's
    own site-packages and shipped whatever it found there.

    ``host_binary`` never falls back to the *node's* triple either. On a Spark
    the two are the same string, so a fallback buys nothing; anywhere else it
    would hand this machine a binary for another operating system, and the
    failure would be an exec error with no clue in it.
    """
    # One directory, one name per triple. Asserted through the refusal,
    # because that is observable whether or not a binary for that triple has
    # been built here — and the path it names is what an operator will go
    # looking in.
    with pytest.raises(MissingAgentBinary) as caught:
        agent_binary("sparc64-unknown-nothing")
    expected = binary_dir() / "spark-pulse-agent-sparc64-unknown-nothing"
    assert str(expected) in str(caught.value)

    # And the control node's own agent is found, wherever it came from: the
    # packaged binary for this triple, or a local cargo build.
    assert host_binary().is_file()
    assert host_target().endswith(("-linux-musl", "-apple-darwin"))


def test_unpacking_refuses_a_sibling_that_merely_shares_a_prefix(tmp_path):
    """The traversal guard compared strings, not paths.

    ``str(target).startswith(str(destination))`` accepts ``/tmp/dest-evil``
    for a destination of ``/tmp/dest``, because the separator is not part of
    the comparison — so a member named ``../dest-evil/x`` escaped a check
    written to stop exactly that.
    """
    import tarfile as tar_module

    from spark_pulse.agent.bundle import AgentBundle, unpack_for_test

    destination = tmp_path / "dest"
    destination.mkdir()
    (tmp_path / "dest-evil").mkdir()

    buffer = io.BytesIO()
    with tar_module.open(fileobj=buffer, mode="w:gz") as tar:
        info = tar_module.TarInfo("../dest-evil/planted")
        payload = b"planted"
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))

    bundle = AgentBundle(
        version="0", digest="0" * 64, data=buffer.getvalue(), target="t"
    )

    with pytest.raises(RuntimeError, match="path traversal"):
        unpack_for_test(bundle, destination)
    assert not (tmp_path / "dest-evil" / "planted").exists()


def test_unpacking_an_ordinary_bundle_still_works(tmp_path):
    """The guard must not refuse the layout every install depends on."""
    from spark_pulse.agent.bundle import build_bundle, unpack_for_test

    binary = tmp_path / "fake-agent"
    binary.write_bytes(b"\x7fELF not really")
    bundle = build_bundle(target="aarch64-unknown-linux-musl", binary=binary)

    destination = unpack_for_test(bundle, tmp_path / "unpacked")

    assert (
        destination / "bin" / "spark-pulse-agent"
    ).read_bytes() == binary.read_bytes()
    assert json.loads((destination / "BUNDLE.json").read_text())["binary_size"] == 15


# ── Which binary a node gets (#170) ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("machine", "target"),
    [
        ("aarch64", "aarch64-unknown-linux-musl"),
        ("arm64", "aarch64-unknown-linux-musl"),
        ("x86_64", "x86_64-unknown-linux-musl"),
        ("amd64", "x86_64-unknown-linux-musl"),
        ("riscv64", ""),
        ("", ""),
    ],
)
def test_a_machine_names_its_target_or_nothing(machine, target):
    from spark_pulse.agent.bundle import target_for_machine

    assert target_for_machine(machine) == target


@pytest.mark.parametrize(
    ("platform", "target"),
    [
        ("linux/arm64", "aarch64-unknown-linux-musl"),
        ("linux/arm64/v8", "aarch64-unknown-linux-musl"),
        ("linux/amd64", "x86_64-unknown-linux-musl"),
        ("darwin/arm64", ""),
        ("linux/s390x", ""),
        ("", ""),
    ],
)
def test_a_reported_platform_names_its_target_or_nothing(platform, target):
    from spark_pulse.agent.bundle import target_for_platform

    assert target_for_platform(platform) == target


class TestIsCurrent:
    DIGESTS = {
        "aarch64-unknown-linux-musl": "arm",
        "x86_64-unknown-linux-musl": "x86",
        "host": "dev",
    }

    @pytest.fixture(autouse=True)
    def shipped(self, monkeypatch):
        from spark_pulse.agent import bundle

        monkeypatch.setattr(bundle, "packaged_digests", lambda: dict(self.DIGESTS))

    def test_a_node_on_its_own_architectures_binary_is_current(self):
        from spark_pulse.agent.bundle import is_current

        assert is_current("arm", "linux/arm64")
        assert is_current("x86", "linux/amd64")

    def test_another_architectures_digest_is_not_current(self):
        from spark_pulse.agent.bundle import is_current

        assert not is_current("arm", "linux/amd64")
        assert not is_current("x86", "linux/arm64")

    def test_the_host_binary_counts_as_shipped(self):
        from spark_pulse.agent.bundle import is_current

        assert is_current("dev", "linux/amd64")

    def test_without_a_platform_any_shipped_digest_counts(self):
        from spark_pulse.agent.bundle import is_current

        assert is_current("arm", "")
        assert is_current("x86", "")
        assert not is_current("other", "")

    def test_no_digest_is_never_current(self):
        from spark_pulse.agent.bundle import is_current

        assert not is_current("", "linux/arm64")


# --- the glibc helper (#247) -------------------------------------------------


@pytest.fixture
def fake_binaries(tmp_path, monkeypatch):
    """A packaged-binary directory holding fake agents; helpers added per test."""
    from spark_pulse.agent import bundle as bundle_module

    monkeypatch.setattr(bundle_module, "binary_dir", lambda: tmp_path)
    monkeypatch.setattr(bundle_module, "_DIGESTS", None)
    monkeypatch.setattr(bundle_module, "_HELPER_DIGESTS", None)
    for name in (
        "spark-pulse-agent-aarch64-unknown-linux-musl",
        "spark-pulse-agent-x86_64-unknown-linux-musl",
    ):
        (tmp_path / name).write_bytes(name.encode())
    return tmp_path


def test_a_bundle_carries_the_helper_and_records_its_digest(fake_binaries):
    import hashlib

    (fake_binaries / "spark-pulse-helper-aarch64-unknown-linux-gnu").write_bytes(
        b"helper-arm"
    )
    bundle = build_bundle(target="aarch64-unknown-linux-musl")
    assert members(bundle) == [
        "BUNDLE.json",
        "bin/spark-pulse-agent",
        "bin/spark-pulse-helper",
    ]
    recorded = manifest(bundle)
    assert recorded["helper_sha256"] == hashlib.sha256(b"helper-arm").hexdigest()
    assert recorded["helper_size"] == len(b"helper-arm")
    assert recorded["helper_protocol"] == 1


def test_the_helper_templates_substituted_are_the_ssh_installers_files(
    fake_binaries,
):
    """``--helper`` writes what ``install-helper`` writes for the same agent."""
    from spark_pulse.agent import bootstrap

    (fake_binaries / "spark-pulse-helper-aarch64-unknown-linux-gnu").write_bytes(b"h")
    bundle = build_bundle(target="aarch64-unknown-linux-musl")
    expected = {
        "helper.toml": bootstrap.render_helper_config(1001),
        **bootstrap.render_helper_units(1001, "spark", "/home/spark"),
    }
    assert set(expected) == {
        n.removeprefix("helper/").removesuffix(".in")
        for n in names(bundle)
        if n.startswith("helper/")
    }
    for fname, want in expected.items():
        text = read_member(bundle, f"helper/{fname}.in")
        got = (
            text.replace(str(bootstrap.HELPER_SENTINEL_UID), "1001")
            .replace(bootstrap.HELPER_SENTINEL_GROUP, "spark")
            .replace(bootstrap.HELPER_SENTINEL_HOME, "/home/spark")
        )
        assert got == want, fname


def test_a_release_with_no_helper_still_builds(fake_binaries):
    bundle = build_bundle(target="x86_64-unknown-linux-musl")
    assert members(bundle) == ["BUNDLE.json", "bin/spark-pulse-agent"]
    assert "helper_sha256" not in manifest(bundle)


def test_the_helper_bundle_is_deterministic_and_executable(fake_binaries, tmp_path):
    (fake_binaries / "spark-pulse-helper-x86_64-unknown-linux-gnu").write_bytes(b"h")
    first = build_bundle(target="x86_64-unknown-linux-musl")
    second = build_bundle(target="x86_64-unknown-linux-musl")
    assert first.data == second.data
    out = unpack_for_test(first, tmp_path / "out")
    assert (out / "bin" / "spark-pulse-helper").stat().st_mode & 0o111


def test_the_helper_changes_the_bundle_digest(fake_binaries):
    without = build_bundle(target="x86_64-unknown-linux-musl")
    (fake_binaries / "spark-pulse-helper-x86_64-unknown-linux-gnu").write_bytes(b"h")
    assert build_bundle(target="x86_64-unknown-linux-musl").digest != without.digest


def test_helper_digests_and_currency_are_per_architecture(fake_binaries, monkeypatch):
    import hashlib

    from spark_pulse.agent.bundle import helper_digests, is_helper_current

    arm = hashlib.sha256(b"arm").hexdigest()
    amd = hashlib.sha256(b"amd").hexdigest()
    (fake_binaries / "spark-pulse-helper-aarch64-unknown-linux-gnu").write_bytes(b"arm")
    (fake_binaries / "spark-pulse-helper-x86_64-unknown-linux-gnu").write_bytes(b"amd")
    monkeypatch.setattr("spark_pulse.agent.bundle._HELPER_DIGESTS", None)
    assert helper_digests() == {
        "aarch64-unknown-linux-gnu": arm,
        "x86_64-unknown-linux-gnu": amd,
    }
    assert is_helper_current(arm, "linux/arm64")
    # The other architecture's helper on an arm node is not current.
    assert not is_helper_current(amd, "linux/arm64")
    assert is_helper_current(amd, "linux/amd64")
    # Platform unknown: any shipped helper counts, as for the agent.
    assert is_helper_current(amd)
    assert not is_helper_current("")
    assert not is_helper_current("nope", "linux/arm64")


def test_a_known_platform_whose_helper_is_not_shipped_is_not_current(
    fake_binaries, monkeypatch
):
    import hashlib

    from spark_pulse.agent.bundle import is_helper_current

    (fake_binaries / "spark-pulse-helper-x86_64-unknown-linux-gnu").write_bytes(b"amd")
    monkeypatch.setattr("spark_pulse.agent.bundle._HELPER_DIGESTS", None)
    # An arm node reporting the x86_64 helper's digest: its own helper is not
    # shipped, so nothing can be current for it.
    assert not is_helper_current(hashlib.sha256(b"amd").hexdigest(), "linux/arm64")


def test_a_caller_supplied_agent_binary_gets_no_packaged_helper(fake_binaries):
    (fake_binaries / "spark-pulse-helper-x86_64-unknown-linux-gnu").write_bytes(b"h")
    mine = fake_binaries / "mine"
    mine.write_bytes(b"agent")
    bundle = build_bundle(target="x86_64-unknown-linux-musl", binary=mine)
    assert members(bundle) == ["BUNDLE.json", "bin/spark-pulse-agent"]


def test_agent_currency_ignores_the_helper(fake_binaries):
    import hashlib

    from spark_pulse.agent.bundle import is_current

    (fake_binaries / "spark-pulse-helper-aarch64-unknown-linux-gnu").write_bytes(b"arm")
    assert not is_current(hashlib.sha256(b"arm").hexdigest(), "linux/arm64")
    agent = hashlib.sha256(b"spark-pulse-agent-aarch64-unknown-linux-musl").hexdigest()
    assert is_current(agent, "linux/arm64")


def test_helper_targets_are_gnu_for_both_architectures():
    from spark_pulse.agent.bundle import helper_target_for_agent_target

    assert (
        helper_target_for_agent_target("aarch64-unknown-linux-musl")
        == "aarch64-unknown-linux-gnu"
    )
    assert (
        helper_target_for_agent_target("x86_64-unknown-linux-musl")
        == "x86_64-unknown-linux-gnu"
    )
    assert helper_target_for_agent_target("sparc64-unknown-nothing") == ""
    # A macOS host target has an architecture the helper knows, and no Linux.
    assert helper_target_for_agent_target("aarch64-apple-darwin") == ""


def test_a_platform_that_maps_to_no_helper_is_never_current(fake_binaries):
    import hashlib

    from spark_pulse.agent.bundle import is_helper_current

    (fake_binaries / "spark-pulse-helper-aarch64-unknown-linux-gnu").write_bytes(b"arm")
    digest = hashlib.sha256(b"arm").hexdigest()
    assert not is_helper_current(digest, "darwin/arm64")
    assert not is_helper_current(digest, "linux/riscv64")


# --- the helper's signature files (#302) -------------------------------------


def test_a_signed_helper_brings_its_signature_and_certificate(fake_binaries):
    base = "spark-pulse-helper-aarch64-unknown-linux-gnu"
    (fake_binaries / base).write_bytes(b"helper-arm")
    (fake_binaries / f"{base}.sig").write_bytes(b"S" * 64)
    (fake_binaries / f"{base}.cert").write_bytes(b"C" * 100)
    (fake_binaries / f"{base}.version").write_text("1.2.3")
    bundle = build_bundle(target="aarch64-unknown-linux-musl")
    assert members(bundle) == [
        "BUNDLE.json",
        "bin/spark-pulse-agent",
        "bin/spark-pulse-helper",
        "bin/spark-pulse-helper.cert",
        "bin/spark-pulse-helper.sig",
    ]
    recorded = manifest(bundle)
    assert recorded["helper_signed"] is True
    assert recorded["helper_target"] == "aarch64-unknown-linux-gnu"


def test_an_unsigned_helper_is_shipped_without_signature_files(fake_binaries):
    from spark_pulse.agent.bundle import helper_signatures

    (fake_binaries / "spark-pulse-helper-aarch64-unknown-linux-gnu").write_bytes(b"h")
    assert helper_signatures("aarch64-unknown-linux-musl") is None
    bundle = build_bundle(target="aarch64-unknown-linux-musl")
    assert "bin/spark-pulse-helper.sig" not in names(bundle)
    assert "helper_signed" not in manifest(bundle)


def test_signature_files_are_not_helper_binaries(fake_binaries, monkeypatch):
    from spark_pulse.agent.bundle import helper_digests

    base = "spark-pulse-helper-x86_64-unknown-linux-gnu"
    (fake_binaries / base).write_bytes(b"h")
    (fake_binaries / f"{base}.sig").write_bytes(b"s")
    (fake_binaries / f"{base}.cert").write_bytes(b"c")
    monkeypatch.setattr("spark_pulse.agent.bundle._HELPER_DIGESTS", None)
    assert list(helper_digests()) == ["x86_64-unknown-linux-gnu"]


# --- the packer verifies the signature it ships (#302) -------------------------


def _signed_helper(directory, payload: bytes, version: str = "1.2.3"):
    """A helper beside a signature and certificate made with test keys."""
    import hashlib

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey

    from spark_pulse.agent import helper_trust as ht

    class Pair:
        """An Ed25519 and an ML-DSA-65 key: one identity, signing both halves."""

        def __init__(self):
            self.ed, self.pq = (
                Ed25519PrivateKey.generate(),
                MLDSA65PrivateKey.generate(),
            )

        def public(self):
            return self.ed.public_key().public_bytes_raw() + (
                self.pq.public_key().public_bytes_raw()
            )

        def sign(self, context, message):
            return self.ed.sign(ht.ed25519_input(context, message)) + self.pq.sign(
                message, context=context
            )

    root, release = Pair(), Pair()
    base = directory / "spark-pulse-helper-aarch64-unknown-linux-gnu"
    base.write_bytes(payload)
    (directory / f"{base.name}.version").write_text(version)
    cert = ht.encode_cert(5, release.public(), ht.SCOPE, 1_800_000_000, 4)
    (directory / f"{base.name}.cert").write_bytes(
        cert + root.sign(ht.CERT_CONTEXT, cert)
    )
    message = ht.bundle_message(
        "aarch64-unknown-linux-gnu", version, 1, hashlib.sha256(payload).digest()
    )
    (directory / f"{base.name}.sig").write_bytes(
        release.sign(ht.BUNDLE_CONTEXT, message)
    )
    return base, [root.public()]


def test_a_matching_signature_is_packed(fake_binaries):
    _, roots = _signed_helper(fake_binaries, b"helper")
    bundle = build_bundle(target="aarch64-unknown-linux-musl", roots=roots)
    assert "bin/spark-pulse-helper.sig" in names(bundle)


def test_a_signature_that_does_not_match_the_payload_fails_the_build(fake_binaries):
    from spark_pulse.agent.bundle import HelperSignatureError

    base, roots = _signed_helper(fake_binaries, b"helper")
    base.write_bytes(b"a rebuilt helper")  # the signature is for the old bytes
    with pytest.raises(HelperSignatureError, match="bundle signature does not match"):
        build_bundle(target="aarch64-unknown-linux-musl", roots=roots, strict=True)
    # By default the agent still ships: the helper is left out, with the reason.
    bundle = build_bundle(target="aarch64-unknown-linux-musl", roots=roots)
    assert "bundle signature does not match" in bundle.helper_error
    assert members(bundle) == ["BUNDLE.json", "bin/spark-pulse-agent"]


def test_a_build_without_ml_dsa_fails_with_the_environment_reason(
    fake_binaries, monkeypatch
):
    from spark_pulse.agent import helper_trust
    from spark_pulse.agent.bundle import HelperSignatureError

    _, roots = _signed_helper(fake_binaries, b"helper")

    def unavailable(*_args, **_kwargs):
        raise helper_trust.MlDsaUnavailable(
            "this cryptography build has no ML-DSA; it needs OpenSSL >= 3.5"
        )

    monkeypatch.setattr(helper_trust, "check_pair", unavailable)
    with pytest.raises(HelperSignatureError, match="no ML-DSA"):
        build_bundle(target="aarch64-unknown-linux-musl", roots=roots, strict=True)


def test_without_roots_nothing_is_verified_at_build(fake_binaries):
    base, _ = _signed_helper(fake_binaries, b"helper")
    base.write_bytes(b"a rebuilt helper")
    bundle = build_bundle(target="aarch64-unknown-linux-musl", roots=[])
    assert manifest(bundle)["helper_signed"] is True


def test_a_signed_helper_without_a_version_is_a_build_error_even_with_no_roots(
    fake_binaries,
):
    from spark_pulse.agent.bundle import HelperSignatureError

    base = "spark-pulse-helper-aarch64-unknown-linux-gnu"
    (fake_binaries / base).write_bytes(b"helper-arm")
    (fake_binaries / f"{base}.sig").write_bytes(b"S" * 64)
    (fake_binaries / f"{base}.cert").write_bytes(b"C" * 100)
    with pytest.raises(HelperSignatureError, match="no recorded version"):
        build_bundle(target="aarch64-unknown-linux-musl", roots=[], strict=True)
    degraded = build_bundle(target="aarch64-unknown-linux-musl", roots=[])
    assert "no recorded version" in degraded.helper_error


def test_a_malformed_roots_file_fails_instead_of_reading_as_no_roots(
    tmp_path, monkeypatch
):
    import spark_pulse.agent.bundle as b
    from spark_pulse.agent.bundle import HelperSignatureError

    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "helper" / "trust").mkdir(parents=True)
    (tmp_path / "helper" / "trust" / "roots.pub").write_text("not hex\n")
    pkg = tmp_path / "spark_pulse" / "agent"
    pkg.mkdir(parents=True)
    monkeypatch.setattr(b, "__file__", str(pkg / "bundle.py"))
    with pytest.raises(HelperSignatureError, match="malformed"):
        b._trust_roots()
    # An installed package (no pyproject beside it) never reads the directory.
    (tmp_path / "pyproject.toml").unlink()
    assert b._trust_roots() == []


def test_the_release_guard_checks_every_signed_helper(fake_binaries):
    from spark_pulse.agent.bundle import HelperSignatureError, verify_packaged_helpers

    base, roots = _signed_helper(fake_binaries, b"helper-arm")
    assert verify_packaged_helpers(roots) == [base.name]
    with pytest.raises(HelperSignatureError):
        verify_packaged_helpers([b"\x01" * 32])
    (fake_binaries / f"{base.name}.cert").unlink()
    with pytest.raises(HelperSignatureError, match="only one"):
        verify_packaged_helpers(roots)


def test_a_verified_helper_is_in_the_bundle_and_carries_no_error(fake_binaries):
    base, roots = _signed_helper(fake_binaries, b"helper-arm")
    bundle = build_bundle(target="aarch64-unknown-linux-musl", roots=roots)
    assert "bin/spark-pulse-helper" in names(bundle) and bundle.helper_error == ""
