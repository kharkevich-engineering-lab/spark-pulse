#!/usr/bin/env python3
"""Hold mypy's findings to a baseline that can only shrink.

mypy reports a few hundred findings on this code base today. Fixing them in
one change is not the point; letting the number grow is the thing to stop. This
runs mypy (configured in ``pyproject.toml``), reduces each finding to
``path: [code] message`` with no line number, so an edit above a finding does
not move it, and compares the multiset with ``scripts/mypy-baseline.txt``:

* a finding the baseline does not have (or has fewer of) fails the run;
* a baseline line nothing matches any more fails too, so a fix has to take its
  line out and the allowance cannot be spent again on something new.

``--update`` rewrites the baseline from the current findings. Use it to record a
*fix*; it refuses to add a line unless ``--allow-new`` is also given.

Findings depend on the dependencies' own types (SQLAlchemy's above all), so CI
and a regeneration install them from ``scripts/types-constraints.txt``:

    pip install -c scripts/types-constraints.txt -e . mypy types-PyYAML types-requests
"""

from __future__ import annotations

import collections
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "scripts" / "mypy-baseline.txt"
FINDING = re.compile(
    r"^(?P<path>[^:\n]+):\d+(?::\d+)?: error: (?P<msg>.*?)(?:  \[(?P<code>[a-z-]+)\])?$"
)


def current() -> collections.Counter[str]:
    # Resolves imports in the environment that has the project's dependencies,
    # which is this interpreter in CI; elsewhere mypy may live in its own venv.
    target = os.environ.get("SPARK_PULSE_TYPES_PYTHON", sys.executable)
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--python-executable",
            target,
            "--no-error-summary",
            "--no-pretty",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if run.returncode not in (0, 1):
        sys.stderr.write(run.stdout + run.stderr)
        raise SystemExit(f"mypy itself failed (exit {run.returncode})")
    found: collections.Counter[str] = collections.Counter()
    for line in run.stdout.splitlines():
        match = FINDING.match(line)
        if match:
            found[f"{match['path']}: [{match['code'] or '-'}] {match['msg']}"] += 1
        elif " error: " in line or line.startswith("error:"):
            # A finding this pattern cannot read would be invisible to the
            # ratchet, which is the one way it could quietly stop counting.
            raise SystemExit(f"unreadable mypy error line: {line!r}")
    return found


def recorded() -> collections.Counter[str]:
    if not BASELINE.is_file():
        return collections.Counter()
    return collections.Counter(
        line
        for line in BASELINE.read_text().splitlines()
        if line and not line.startswith("#")
    )


def main() -> int:
    found = current()
    base = recorded()
    if "--update" in sys.argv:
        added = found - base
        if added and "--allow-new" not in sys.argv:
            print(
                "refusing to record findings the baseline does not have:",
                file=sys.stderr,
            )
            for line in sorted(added):
                print(f"  {line}", file=sys.stderr)
            print(
                "fix them; --allow-new records them anyway (say why in the PR)",
                file=sys.stderr,
            )
            return 1
        lines = sorted(found.elements())
        BASELINE.write_text(
            "# mypy findings accepted today; scripts/check-types.py lets this only shrink.\n"
            + "".join(f"{line}\n" for line in lines)
        )
        print(f"baseline written: {len(lines)} findings")
        return 0

    new = found - base
    gone = base - found
    print(f"mypy: {sum(found.values())} findings, baseline {sum(base.values())}")
    if new:
        print("\nNEW findings (fix them; the baseline does not grow):")
        for line, count in sorted(new.items()):
            print(f"  {line}" + (f"  (x{count})" if count > 1 else ""))
    if gone:
        print(
            "\nFixed findings still in the baseline (run scripts/check-types.py --update):"
        )
        for line, count in sorted(gone.items()):
            print(f"  {line}" + (f"  (x{count})" if count > 1 else ""))
    return 1 if new or gone else 0


if __name__ == "__main__":
    raise SystemExit(main())
