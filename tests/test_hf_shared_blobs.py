"""#296: each model in the hub cache stays self-contained.

The import-time tests run a fresh interpreter, because the switch is read when
``huggingface_hub`` is imported and this process imported it long ago.  The
network test goes through the real download path against the real library.
"""

import importlib
import os
import re
import shutil
import subprocess
import sys
import time

import pytest

models_tool = importlib.import_module("spark_pulse.tools.models")


def _run(code: str, **env_overrides: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "HF_HUB_DISABLE_SHARED_BLOBS"}
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True
    )


def test_the_switch_is_set_before_the_hub_is_imported():
    """Importing the package alone, with the variable unset, makes the hub read
    it as True: that is the ordering."""
    out = _run(
        "import spark_pulse, huggingface_hub.constants as c; "
        "print(c.HF_HUB_DISABLE_SHARED_BLOBS)"
    )
    assert out.returncode == 0 and out.stdout.strip() == "True", out.stderr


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


class _NetworkTrouble(Exception):
    """The hub or the network, not the code under test."""


#: What a job's ``error`` says when the hub or the wire let it down: an
#: ``HfHubHTTPError`` 429 or 5xx, or a connection failure from requests/httpx.
_NETWORK_ERROR = re.compile(
    r"\b(429|5\d\d)\b|connect|timed? ?out|temporary failure|name resolution"
    r"|reset by peer|remote(ly)? ?(protocol|disconnected)|network is unreachable",
    re.IGNORECASE,
)

REPO_ID = "hf-internal-testing/tiny-random-gpt2"
PATTERNS = ["config.json", "*.txt"]
SOURCE = {"name": "hf", "type": "hf_hub", "endpoint": "", "token_secret": ""}


def _download_once(hub_home) -> None:
    """One attempt. A network failure raises ``_NetworkTrouble``; anything
    else that is wrong is an ``AssertionError`` and fails at once."""
    plan = models_tool._plan_files(REPO_ID, SOURCE, None, PATTERNS)
    if not plan:
        # ``_plan_files`` answers [] for any failure of the listing, so an
        # empty plan is the hub not answering.
        raise _NetworkTrouble("model_info(files_metadata=True) gave no files")
    assert all(entry["size"] > 0 for entry in plan), plan
    expected = {entry["path"]: entry["size"] for entry in plan}

    repo = hub_home / models_tool.repo_dir_name(REPO_ID)
    models_tool.clear_finished_downloads()
    job = models_tool.start_download(REPO_ID, allow_patterns=PATTERNS)
    deadline = time.monotonic() + 120
    done = None
    while time.monotonic() < deadline:
        done = models_tool.get_download(job["id"])
        if done and done["status"] in ("completed", "failed", "cancelled"):
            break
        time.sleep(0.5)
    if (
        done
        and done["status"] == "failed"
        and _NETWORK_ERROR.search(str(done.get("error")))
    ):
        raise _NetworkTrouble(str(done["error"]))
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


@pytest.mark.skipif(
    os.environ.get("SPARK_PULSE_NETWORK_TESTS") != "1",
    reason="needs the network; set SPARK_PULSE_NETWORK_TESTS=1",
)
def test_a_real_download_is_self_contained_and_counted_in_full(tmp_path, monkeypatch):
    """Through the real download path and the real library: the sizes the hub
    reports are what land and what the job counts, and no link resolves outside
    the repository directory. A hub blip is retried once on a clean cache and
    then skipped; a wrong result fails immediately."""
    home = tmp_path / "hf"
    hub_home = home / "hub"
    monkeypatch.setenv("HF_HOME", str(home))

    for attempt in (1, 2):
        shutil.rmtree(hub_home, ignore_errors=True)
        hub_home.mkdir(parents=True)
        try:
            _download_once(hub_home)
            return
        except _NetworkTrouble as exc:
            if attempt == 2:
                pytest.skip(f"the hub did not answer twice: {exc}")
            time.sleep(5)
