"""The shipped agent carries no generated gRPC server stubs.

``test-server`` exists for the agent's own tests (an enrolment listener in
``tests/trust_bundle.rs``). It must stay out of ``default``, out of
``[dependencies]`` and out of every build that is not a test, so a plain
``cargo build --release`` links client stubs only.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

AGENT = Path(__file__).resolve().parent.parent / "agent"


def manifest() -> dict:
    return tomllib.loads((AGENT / "Cargo.toml").read_text())


def test_the_server_stubs_are_not_a_default_feature():
    features = manifest()["features"]
    assert "test-server" in features
    assert "test-server" not in features.get("default", [])
    for name, members in features.items():
        if name != "test-server":
            assert "test-server" not in members, name


def test_only_the_dev_dependencies_turn_them_on():
    data = manifest()
    for table in ("dependencies", "build-dependencies"):
        for dependency, spec in data.get(table, {}).items():
            if isinstance(spec, dict):
                assert "test-server" not in spec.get("features", []), dependency
    own = data["dev-dependencies"]["spark-pulse-agent"]
    assert "test-server" in own["features"]


def test_the_build_script_generates_servers_only_for_that_feature():
    script = (AGENT / "build.rs").read_text()
    assert 'build_server(std::env::var_os("CARGO_FEATURE_TEST_SERVER").is_some())' in (
        " ".join(script.split())
    )
