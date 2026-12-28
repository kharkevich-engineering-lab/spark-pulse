#!/usr/bin/env python3
"""Work out which areas of the repository a pull request touches.

CI uses it to skip jobs a change cannot affect. It fails open: when in doubt
(an unknown path, an event that is not a plain PR, a PR into ``main``, a git
error, a change to the workflow or to this script) every area is true.

    ci-changes.py areas                 print ``area=true|false`` lines
                                        (GITHUB_OUTPUT format)
    ci-changes.py result                judge the ``needs`` JSON in $NEEDS

``areas`` reads EVENT_NAME, BASE_REF, BASE_SHA and HEAD_SHA from the
environment. The diff is against the PR's own base, which for a stacked PR is
another PR's branch.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

AREAS = ("agent", "helper", "python", "ui", "e2e", "topology", "site")

# A change here runs everything.
EVERYTHING = (
    r"^\.github/workflows/unit-tests\.yml$",
    r"^\.github/actions/",
    r"^scripts/ci-changes\.py$",
    r"^tests/test_ci_changes\.py$",
    r"^\.pre-commit-config\.yaml$",
)

# path pattern -> areas it triggers. A path may match several rows.
RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # The node binaries, their protocol and what builds them.
    (r"^agent/", ("agent", "topology", "python")),
    # The agent is built with the helper crate (a path dependency).
    (r"^helper/", ("helper", "agent", "topology", "python")),
    (r"\.proto$", ("agent", "helper", "python", "e2e", "topology")),
    # Protos, stubs and the vectors the crates' own tests include.
    (r"^spark_pulse/agent/", ("agent", "helper")),
    (r"^scripts/[^/]*agent[^/]*$", ("agent", "python", "topology")),
    (r"^scripts/[^/]*(helper|ebpf|bpf)[^/]*$", ("helper", "python")),
    # The advisory policy both crates are checked against; Python pins it.
    (r"^deny\.toml$", ("agent", "helper", "python")),
    # Fixtures and shared test data are read by the crates and by Python.
    (r"(^|/)fixtures?/|^tests/data/", ("agent", "helper", "python")),
    # The control plane and its tests.
    (r"^spark_pulse/", ("python", "e2e", "topology")),
    (r"^tests/", ("python", "topology")),
    (r"^scripts/", ("python", "e2e", "topology")),
    (r"^pyproject\.toml$", ("python", "e2e", "topology")),
    # The SPA. Python tests parse its i18n files.
    (r"^web/src/i18n/", ("ui", "e2e", "python")),
    (r"^web/", ("ui", "e2e")),
    # Docs are read by Python tests (the helper catalogue) and built into the site.
    (r"^docs/", ("python", "site")),
    # The site reads docs/ in place, the schemas from the package and the
    # app's own font; the site's own files build nothing else.
    (r"^site/", ("site",)),
    (r"^spark_pulse/schemas/", ("site",)),
    (r"^web/public/assets/fonts/", ("site",)),
    (r"^\.github/workflows/pages\.yml$", ("site",)),
    (r"^[^/]+\.md$", ("python",)),
    (r"^\.github/", ("python",)),
    (r"^(LICENSE|\.gitignore|\.gitattributes)$", ()),
)


def areas_of(files: list[str]) -> dict[str, bool]:
    """``{area: needed}`` for a list of changed paths."""
    if not files:
        return {a: True for a in AREAS}  # an empty diff is a surprise: run
    needed = {a: False for a in AREAS}
    for path in files:
        if any(re.search(p, path) for p in EVERYTHING):
            return {a: True for a in AREAS}
        matched = False
        for pattern, hits in RULES:
            if re.search(pattern, path):
                matched = True
                for area in hits:
                    needed[area] = True
        if not matched:
            return {a: True for a in AREAS}  # unknown path: run everything
    return needed


def changed_files(base_sha: str, head_sha: str) -> list[str]:
    out = subprocess.run(
        # Without rename detection: a file moved out of an area changes it too,
        # and a detected rename lists only the new path.
        ["git", "diff", "--name-only", "--no-renames", f"{base_sha}...{head_sha}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [line for line in out.splitlines() if line]


def decide(env: dict[str, str]) -> dict[str, bool]:
    everything = {a: True for a in AREAS}
    if env.get("EVENT_NAME") != "pull_request":
        return everything  # a manual run or a push: the whole suite
    if env.get("BASE_REF") == "main":
        return everything  # the release PR is always fully tested
    try:
        return areas_of(changed_files(env["BASE_SHA"], env["HEAD_SHA"]))
    except (KeyError, subprocess.CalledProcessError, OSError) as exc:
        print(f"could not read the diff ({exc}); running everything", file=sys.stderr)
        return everything


def result(needs: dict) -> tuple[bool, str]:
    """Is the run fine? A job may be skipped; it may not fail or be cancelled."""
    if needs.get("changes", {}).get("result") != "success":
        return (
            False,
            "the changes job did not succeed: nothing can be trusted as skipped",
        )
    bad = {
        name: info.get("result")
        for name, info in needs.items()
        if info.get("result") not in ("success", "skipped")
    }
    if bad:
        return False, f"not successful: {bad}"
    return True, "every job succeeded or was skipped on purpose"


def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else "areas"
    if command == "result":
        ok, why = result(json.loads(os.environ.get("NEEDS", "{}")))
        print(why)
        return 0 if ok else 1
    needed = decide(dict(os.environ))
    lines = [f"{area}={'true' if needed[area] else 'false'}" for area in AREAS]
    print("\n".join(lines))
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
