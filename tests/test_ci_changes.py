"""The path-to-area mapping that decides which CI jobs run."""

import importlib.util
import subprocess
from pathlib import Path

import pytest
import yaml

_spec = importlib.util.spec_from_file_location(
    "ci_changes", Path(__file__).resolve().parent.parent / "scripts" / "ci-changes.py"
)
ci = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci)


def on(*files):
    return {a for a, needed in ci.areas_of(list(files)).items() if needed}


def test_a_docs_file_runs_only_what_reads_docs_and_the_site_build():
    assert on("docs/guide/tour.md") == {"python", "site"}


def test_the_site_runs_only_the_site_build():
    assert on("site/src/pages/index.astro", "site/package-lock.json") == {"site"}


def test_what_the_site_builds_in_from_elsewhere_runs_it():
    assert "site" in on("spark_pulse/schemas/recipe-v2.schema.json")
    assert "site" in on("web/public/assets/fonts/inter-latin-variable.woff2")
    assert "site" in on(".github/workflows/pages.yml")
    assert "site" not in on("web/src/pages/Runs.tsx")


def test_a_web_source_runs_the_ui_and_e2e_not_python_or_the_crates():
    assert on("web/src/pages/Runs.tsx") == {"ui", "e2e"}


def test_the_i18n_files_are_read_by_python_tests_too():
    assert on("web/src/i18n/en.json") == {"ui", "e2e", "python"}


def test_an_agent_change_runs_the_agent_jobs_and_topology_not_the_helper():
    got = on("agent/src/main.rs")
    assert {"agent", "topology"} <= got and "helper" not in got and "ui" not in got


def test_a_helper_change_runs_the_agent_too_since_it_is_built_in():
    got = on("helper/src/catalogue.rs")
    assert {"helper", "agent", "python"} <= got
    assert "ui" not in got


def test_data_the_crates_include_from_the_package_runs_them():
    assert {"agent", "helper", "python"} <= on(
        "spark_pulse/agent/nmcli_listing_vectors.tsv"
    )


def test_a_proto_runs_both_crates():
    assert {"agent", "helper"} <= on("spark_pulse/agent/protos/agent.proto")


def test_a_build_script_runs_its_own_crate():
    assert "helper" in on("scripts/build-helper-ebpf.sh")
    assert "agent" in on("scripts/build-agent.sh")
    assert "agent" not in on("scripts/build-helper.sh")


def test_control_plane_code_runs_python_e2e_and_topology():
    assert on("spark_pulse/tools/models.py") == {"python", "e2e", "topology"}


def test_a_fixture_runs_the_crates_and_python():
    assert {"agent", "helper", "python"} <= on("tests/data/schema_v1.json")


def test_the_workflow_or_this_script_runs_everything():
    assert on(".github/workflows/unit-tests.yml") == set(ci.AREAS)
    assert on("scripts/ci-changes.py") == set(ci.AREAS)


def test_an_unknown_path_and_an_empty_diff_run_everything():
    assert on("somewhere/new/file.bin") == set(ci.AREAS)
    assert on() == set(ci.AREAS)


def test_one_unknown_path_among_known_ones_runs_everything():
    assert on("docs/a.md", "weird/thing") == set(ci.AREAS)


@pytest.mark.parametrize(
    "env",
    [
        {"EVENT_NAME": "workflow_dispatch"},
        {"EVENT_NAME": "push", "BASE_REF": "next"},
        {
            "EVENT_NAME": "pull_request",
            "BASE_REF": "main",
            "BASE_SHA": "a",
            "HEAD_SHA": "b",
        },
        {"EVENT_NAME": "pull_request", "BASE_REF": "next"},  # no shas: fail open
        {
            "EVENT_NAME": "pull_request",
            "BASE_REF": "next",
            "BASE_SHA": "nope",
            "HEAD_SHA": "nope",
        },
    ],
)
def test_anything_but_a_plain_pr_diff_runs_everything(env):
    assert all(ci.decide(env).values())


def test_the_result_job_accepts_skips_and_rejects_failures_and_cancellations():
    ok = {
        "changes": {"result": "success"},
        "a": {"result": "skipped"},
        "b": {"result": "success"},
    }
    assert ci.result(ok)[0]
    assert not ci.result({**ok, "b": {"result": "cancelled"}})[0]
    assert not ci.result({**ok, "b": {"result": "failure"}})[0]
    assert not ci.result({**ok, "changes": {"result": "failure"}})[0]


def test_a_file_moved_out_of_an_area_still_counts_for_it(tmp_path, monkeypatch):
    def git(*args):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        return subprocess.run(
            ["git", *who, *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q")
    (tmp_path / "agent").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "agent" / "notes.md").write_text("the same words\n" * 20)
    git("add", "-A")
    git("commit", "-qm", "one")
    base = git("rev-parse", "HEAD")
    git("mv", "agent/notes.md", "docs/notes.md")
    git("commit", "-qm", "two")
    monkeypatch.chdir(tmp_path)
    files = ci.changed_files(base, git("rev-parse", "HEAD"))
    assert sorted(files) == ["agent/notes.md", "docs/notes.md"]


def test_the_result_job_waits_for_every_other_job():
    """A job left out of its ``needs`` could fail with the result still green."""
    path = Path(__file__).resolve().parent.parent / ".github/workflows/unit-tests.yml"
    jobs = yaml.safe_load(path.read_text())["jobs"]
    assert set(jobs["ci-result"]["needs"]) == set(jobs) - {"ci-result"}
