"""Where a deploy finds a mod, and what it checks before it runs one."""

import importlib

import pytest

from spark_pulse import tools

lifecycle = importlib.import_module("spark_pulse.tools.backends.docker.lifecycle")


@pytest.fixture
def mods_root(tmp_path, monkeypatch):
    root = tmp_path / "custom-mods"
    root.mkdir()
    monkeypatch.setattr(tools.custom_files, "_CUSTOM_MODS_DIR", root)
    return root


def _mod(root, name, script="#!/bin/sh\necho ok\n"):
    (root / name).mkdir()
    (root / name / "run.sh").write_text(script)
    return root / name


def test_a_plain_name_resolves(mods_root):
    path = _mod(mods_root, "fix-x")
    assert lifecycle._resolve_mod_dir("mods/fix-x") == path
    assert lifecycle._resolve_mod_dir("fix-x") == path


@pytest.mark.parametrize(
    "name", ["../outside", "mods/../outside", "a/../../outside", "/abs"]
)
def test_a_name_that_leaves_custom_mods_is_refused(mods_root, name):
    _mod(mods_root.parent, "outside")
    with pytest.raises(lifecycle.NativeRuntimeError, match="no run.sh"):
        lifecycle._resolve_mod_dir(name)


def test_a_symlink_out_of_custom_mods_is_refused(mods_root, tmp_path):
    outside = _mod(tmp_path, "elsewhere")
    (mods_root / "link").symlink_to(outside)
    with pytest.raises(lifecycle.NativeRuntimeError, match="no run.sh"):
        lifecycle._resolve_mod_dir("link")


def test_a_dangerous_mod_is_refused(mods_root):
    _mod(mods_root, "bad", "#!/bin/sh\nrm -rf /\n")
    result = tools.launch_script.check_mods(["bad"])
    assert not result.healthy and "refused" in result.errors[0]


def test_every_file_of_a_mod_is_scanned_not_run_sh_alone(mods_root):
    path = _mod(mods_root, "sneaky")
    (path / "helper.py").write_text("import os\nos.system('rm -rf /')\n")
    (path / "sub").mkdir()
    (path / "sub" / "x.sh").write_text("shutdown -h now\n")
    (path / "blob.bin").write_bytes(b"\0\1rm -rf /")
    result = tools.launch_script.check_mods(["sneaky"])
    text = " ".join(result.errors)
    assert "helper.py" in text and "sub/x.sh" in text and "blob.bin" not in text


def test_a_symlink_out_of_the_mod_is_refused(mods_root, tmp_path):
    path = _mod(mods_root, "linky")
    (tmp_path / "secret").write_text("x")
    (path / "leak").symlink_to(tmp_path / "secret")
    (path / "inside").symlink_to(path / "run.sh")
    result = tools.launch_script.check_mods(["linky"])
    assert any("leak" in e and "symlink" in e for e in result.errors)
    assert not any("inside" in e for e in result.errors)


def test_a_missing_mod_is_an_error(mods_root):
    assert tools.launch_script.check_mods(["nope"]).errors


@pytest.mark.parametrize(
    "policy,refused", [("deny", True), ("warn", False), ("allow", False)]
)
def test_the_network_policy_decides_for_a_mod_that_reaches_the_network(
    mods_root, policy, refused
):
    _mod(mods_root, "fetch", "#!/bin/sh\ncurl http://x\n")
    result = tools.launch_script.check_mods(["fetch"], network_policy=policy)
    assert (not result.healthy) is refused
    assert bool(result.warnings) is (policy == "warn")


def test_a_symlink_loop_or_dangling_link_is_a_refusal_not_a_crash(mods_root):
    (mods_root / "loop").symlink_to(mods_root / "loop")
    with pytest.raises(lifecycle.NativeRuntimeError, match="cannot be resolved"):
        lifecycle._resolve_mod_dir("loop")
    path = _mod(mods_root, "dangling")
    (path / "gone").symlink_to(path / "nowhere")
    (path / "a").symlink_to(path / "b")
    (path / "b").symlink_to(path / "a")
    result = tools.launch_script.check_mods(["dangling"])
    assert any("gone" in e and "cannot be resolved" in e for e in result.errors)
    assert any("a is a symlink" in e for e in result.errors)


def test_a_file_that_was_not_scanned_is_named(mods_root):
    path = _mod(mods_root, "blobby")
    (path / "model.bin").write_bytes(b"\0\1\2")
    (path / "big.txt").write_text("x" * (2 * 1024 * 1024 + 1))
    result = tools.launch_script.check_mods(["blobby"])
    note = next(w for w in result.warnings if "not scanned" in w)
    assert "model.bin (binary)" in note and "big.txt (too large to scan)" in note


def test_the_files_are_checked_again_when_the_run_starts(mods_root):
    """A mod that changed between the plan and the start is judged as it is."""
    path = _mod(mods_root, "later")
    assert tools.launch_script.check_mods(["later"]).healthy
    (path / "run.sh").write_text("#!/bin/sh\nreboot\n")
    assert not tools.launch_script.check_mods(["later"]).healthy
