"""#296: each model in the hub cache stays self-contained.

The import-time tests run a fresh interpreter, because the switch is read when
``huggingface_hub`` is imported and this process imported it long ago.  The
network test goes through the real download path against the real library.
"""

import functools
import importlib
import os
import subprocess
import sys
import time

import pytest

models_tool = importlib.import_module("spark_pulse.tools.models")

OLD_HUB = "huggingface_hub < 1.32 in this environment; upgrade it"


def _run(code: str, **env_overrides: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "HF_HUB_DISABLE_SHARED_BLOBS"}
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True
    )


def _hub_has_the_switch() -> bool:
    out = _run(
        "import huggingface_hub.constants as c; "
        "print(hasattr(c, 'HF_HUB_DISABLE_SHARED_BLOBS'))"
    )
    return out.stdout.strip() == "True"


needs_new_hub = pytest.mark.skipif(not _hub_has_the_switch(), reason=OLD_HUB)


@needs_new_hub
def test_the_switch_is_set_before_the_hub_is_imported():
    """Importing the package alone, with the variable unset, makes the hub read
    it as True: that is the ordering."""
    out = _run(
        "import spark_pulse, huggingface_hub.constants as c; "
        "print(c.HF_HUB_DISABLE_SHARED_BLOBS)"
    )
    assert out.returncode == 0 and out.stdout.strip() == "True", out.stderr


@needs_new_hub
@pytest.mark.parametrize(
    "value, constant, warns",
    [("0", "False", "True"), ("1", "True", "False")],
)
def test_an_operators_own_value_wins_and_is_warned_about(value, constant, warns):
    out = _run(
        "import spark_pulse, huggingface_hub.constants as c; "
        "print(c.HF_HUB_DISABLE_SHARED_BLOBS, "
        "bool(spark_pulse.shared_blobs_warning()))",
        HF_HUB_DISABLE_SHARED_BLOBS=value,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == f"{constant} {warns}", out.stderr


def _retry_once(func):
    """A hub blip must not fail the build: one more try, then the real error."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception:
            time.sleep(5)
            return func(*args, **kwargs)

    return wrapper


@pytest.fixture
def hub_home(tmp_path, monkeypatch):
    home = tmp_path / "hf"
    (home / "hub").mkdir(parents=True)
    monkeypatch.setenv("HF_HOME", str(home))
    return home / "hub"


@pytest.mark.skipif(
    os.environ.get("SPARK_PULSE_NETWORK_TESTS") != "1",
    reason="needs the network; set SPARK_PULSE_NETWORK_TESTS=1",
)
@_retry_once
def test_a_real_download_is_self_contained_and_counted_in_full(hub_home, tmp_path):
    """Through the real download path and the real library: the sizes the hub
    reports for the files are what land and what the job counts, and no link
    resolves outside the repository directory."""
    repo_id = "hf-internal-testing/tiny-random-gpt2"
    patterns = ["config.json", "*.txt"]
    source = {"name": "hf", "type": "hf_hub", "endpoint": "", "token_secret": ""}

    plan = models_tool._plan_files(repo_id, source, None, patterns)
    assert plan, "model_info(files_metadata=True) gave no sizes"
    assert all(entry["size"] > 0 for entry in plan), plan
    expected = {entry["path"]: entry["size"] for entry in plan}

    repo = hub_home / models_tool.repo_dir_name(repo_id)
    models_tool.clear_finished_downloads()
    job = models_tool.start_download(repo_id, allow_patterns=patterns)
    deadline = time.monotonic() + 120
    done = None
    while time.monotonic() < deadline:
        done = models_tool.get_download(job["id"])
        if done and done["status"] in ("completed", "failed", "cancelled"):
            break
        time.sleep(0.5)
    assert done and done["status"] == "completed", done

    snapshot = next((repo / "snapshots").iterdir())
    for name, size in expected.items():
        assert (snapshot / name).stat().st_size == size, name
    assert done["bytes_done"] == sum(expected.values())
    assert not list((repo / "blobs").glob("*.incomplete"))

    root = repo.resolve()
    for entry in repo.rglob("*"):
        if entry.is_symlink():
            assert entry.resolve().is_relative_to(root), entry
