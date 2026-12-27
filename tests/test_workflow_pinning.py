"""The release pipeline: what it runs is named by digest, and the job that
builds the wheel cannot publish it."""

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
#: unit-tests.yml is pinned in its own change; it is the only exception.
PINNED = ["release.yml", "pages.yml", "pr-title.yml"]
SHA = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


def _steps(name):
    doc = yaml.safe_load((WORKFLOWS / name).read_text())
    for job_id, job in doc["jobs"].items():
        for step in job.get("steps", []):
            yield job_id, step


def test_every_action_is_pinned_by_commit_sha():
    unpinned = [
        f"{name}:{job}: {step['uses']}"
        for name in PINNED
        for job, step in _steps(name)
        if "uses" in step and not SHA.match(step["uses"])
    ]
    assert unpinned == []


def test_pins_carry_their_version_in_a_comment():
    for name in PINNED:
        for line in (WORKFLOWS / name).read_text().splitlines():
            if "uses:" in line and "@" in line:
                assert re.search(r"@[0-9a-f]{40} # \S+", line), line


def test_semantic_release_and_plugins_are_pinned():
    for job, step in _steps("release.yml"):
        if "semantic-release-action" not in step.get("uses", ""):
            continue
        with_ = step["with"]
        assert re.fullmatch(r"\d+\.\d+\.\d+", str(with_["semantic_version"]))
        for plugin in with_["extra_plugins"].split():
            assert re.search(r"@\d+\.\d+\.\d+$", plugin), plugin


def test_the_wheel_is_built_where_nothing_can_publish():
    doc = yaml.safe_load((WORKFLOWS / "release.yml").read_text())
    wheel = doc["jobs"]["wheel"]
    assert wheel["permissions"] == {"contents": "read"}
    assert "environment" not in wheel
    text = json.dumps(wheel["steps"])
    assert "release.sh" in text
    assert "pypi-publish" not in text and "semantic-release-action" not in text
    release = doc["jobs"]["release"]
    assert "wheel" in release["needs"]
    assert "release.sh" not in json.dumps(release["steps"])
    config = json.loads((ROOT / ".releaserc").read_text())
    assert "@semantic-release/exec" not in json.dumps(config["plugins"])


def test_the_agent_container_build_is_locked_and_pinned_by_digest():
    text = (ROOT / "scripts" / "build-agent.sh").read_text()
    assert re.search(r"docker\.io/library/rust:[\w.-]+@sha256:[0-9a-f]{64}", text)
    assert "cargo build --release --locked --target '\"$TARGET\"'" in text


def test_one_sha_is_never_used_under_two_actions():
    owners: dict[str, set[str]] = {}
    for name in PINNED:
        for _job, step in _steps(name):
            if "uses" in step:
                action, _, sha = step["uses"].partition("@")
                owners.setdefault(sha, set()).add(action)
    assert {sha: a for sha, a in owners.items() if len(a) > 1} == {}
