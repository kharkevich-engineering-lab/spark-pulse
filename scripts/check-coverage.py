#!/usr/bin/env python3
"""Hold Python line coverage to floors that only rise.

Reads the ``.coverage`` data a ``pytest --cov=spark_pulse`` run left in the
working directory and compares it with ``scripts/coverage-floors.json``: one
floor for the package and one per file whose untested lines are the dangerous
ones (the agent's wire, the model store, the run lifecycle). A floor is set a
little under what is measured, so noise does not fail a run and a real drop
does. Raise it when the measure rises; never lower it.

``--print`` shows the measured numbers without judging them.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLOORS = ROOT / "scripts" / "coverage-floors.json"


def measured() -> dict[str, float]:
    if not (ROOT / ".coverage").exists() and not list(ROOT.glob(".coverage.*")):
        raise SystemExit(
            "no .coverage data in the repository root: run the tests with "
            "--cov=spark_pulse first (pytest --cov=spark_pulse --cov-report=)"
        )
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "coverage.json"
        run = subprocess.run(
            [sys.executable, "-m", "coverage", "json", "-o", str(out), "-q"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        if run.returncode != 0:
            raise SystemExit(f"coverage json failed:\n{run.stdout}{run.stderr}")
        data = json.loads(out.read_text())
    result = {"total": data["totals"]["percent_covered"]}
    for name, info in data["files"].items():
        result[name] = info["summary"]["percent_covered"]
    return result


def main() -> int:
    floors = json.loads(FLOORS.read_text())
    seen = measured()
    wanted = {"total": floors["total"], **floors["files"]}
    failures = []
    print(f"{'file':<58}{'measured':>10}{'floor':>8}")
    for name, floor in wanted.items():
        if name not in seen:
            failures.append(
                f"{name}: not measured (was the file renamed or the run partial?)"
            )
            print(f"{name:<58}{'-':>10}{floor:>8}")
            continue
        print(f"{name:<58}{seen[name]:>9.2f}%{floor:>7}%")
        if seen[name] < floor:
            failures.append(f"{name}: {seen[name]:.2f}% is under its floor of {floor}%")
        elif seen[name] > floor + 3:
            print(
                f"  note: {name} is {seen[name] - floor:.1f} points over its floor; raise it"
            )
    if "--print" in sys.argv:
        return 0
    for line in failures:
        print(f"::error::{line}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
