"""The node-side crates are checked for advisories, and an ignore says why."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def test_every_ignored_advisory_has_a_written_reason():
    config = tomllib.loads((REPO / "deny.toml").read_text())
    for entry in config["advisories"]["ignore"]:
        assert isinstance(entry, dict), f"{entry!r}: use {{ id = ..., reason = ... }}"
        assert entry.get("id") and len(entry.get("reason", "")) > 20, entry


def test_the_policy_fails_on_vulnerabilities_yanked_and_sources_but_only_direct_unmaintained():
    config = tomllib.loads((REPO / "deny.toml").read_text())
    advisories = config["advisories"]
    assert advisories["yanked"] == "deny"
    assert advisories["unmaintained"] == "workspace"
    sources = config["sources"]
    assert sources["unknown-registry"] == "deny" and sources["unknown-git"] == "deny"


def test_ci_checks_both_crates_against_that_config():
    workflow = (REPO / ".github/workflows/unit-tests.yml").read_text()
    for crate in ("agent", "helper"):
        assert (
            f"cargo deny --manifest-path {crate}/Cargo.toml --config deny.toml "
            "check advisories sources" in workflow
        )


def test_ci_installs_the_cargo_deny_that_was_tested():
    workflow = (REPO / ".github/workflows/unit-tests.yml").read_text()
    assert "tool: cargo-deny@0.20.2" in workflow
    assert "install-action@cargo-deny" not in workflow


def test_ci_lints_and_tests_the_helper_on_macos_beside_the_agent():
    workflow = (REPO / ".github/workflows/unit-tests.yml").read_text()
    job = workflow.split("  rust-agent-macos:")[1].split("\n  rust-")[0]
    assert "runs-on: macos-15" in job
    assert "cargo +1.100.1 clippy --all-targets -- -D warnings" in job
    assert "cargo +1.100.1 test" in job
