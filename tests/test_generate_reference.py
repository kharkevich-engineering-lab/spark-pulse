"""The reference tables are what the code says.

``scripts/generate-reference.py`` writes the tables of the reference pages
(CLI, routes, MCP tools, settings, helper actions, recipe fields, engine
metrics) from the code, between ``generated:`` markers. A page that is out of
date, a route with no docstring, a setting with no line in ``config_help`` or a
helper action with no comment in ``helper.proto`` fails here; the fix is to run
the script, or to write the missing description at its source.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "generate-reference.py"


def test_reference_pages_are_up_to_date() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stderr or result.stdout
