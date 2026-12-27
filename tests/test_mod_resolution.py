"""Where a deploy finds a mod, and what it checks before it runs one."""

import importlib

import pytest

from spark_pulse import tools
from spark_pulse.config import config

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


def test_a_dangerous_mod_is_refused_before_it_is_copied(mods_root):
    _mod(mods_root, "bad", "#!/bin/sh\nrm -rf /\n")
    with pytest.raises(lifecycle.NativeRuntimeError, match="refused"):
        lifecycle._resolve_mod_dir("bad")


@pytest.mark.parametrize(
    "policy,refused", [("deny", True), ("warn", False), ("allow", False)]
)
def test_the_network_policy_decides_for_a_mod_that_reaches_the_network(
    mods_root, monkeypatch, policy, refused
):
    path = _mod(mods_root, "fetch", "#!/bin/sh\ncurl http://x\n")
    monkeypatch.setattr(
        type(config), "mod_network_policy", property(lambda self: policy)
    )
    if refused:
        with pytest.raises(lifecycle.NativeRuntimeError, match="network"):
            lifecycle._resolve_mod_dir("fetch")
    else:
        assert lifecycle._resolve_mod_dir("fetch") == path
