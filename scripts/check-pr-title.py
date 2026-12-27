#!/usr/bin/env python3
"""Check a pull request title against the conventional-commit rule.

The title comes from the PR_TITLE environment variable, never from the command
line or a workflow expression, so nothing in it is ever parsed as code.
Exit status 1 with the reason when it does not match.
"""

from __future__ import annotations

import os
import re
import sys

TYPES = ("fix", "feat", "docs", "ci", "chore", "build", "test")
TITLE = re.compile(
    r"^(?P<type>[a-z]+)(\((?P<scope>[^)]+)\))?(?P<breaking>!)?: (?P<subject>.+)$"
)


def problem(title: str) -> str:
    """Why ``title`` is not acceptable, or an empty string."""
    match = TITLE.match(title.strip())
    if not match:
        return f"{title!r} is not 'type: subject' (or 'type(scope): subject')"
    if match["type"] not in TYPES:
        return f"the type {match['type']!r} is not one of {', '.join(TYPES)}"
    if match["subject"][0].isupper():
        return (
            f"the subject {match['subject']!r} must not start with an uppercase letter"
        )
    return ""


def main() -> int:
    title = os.environ.get("PR_TITLE", "")
    reason = problem(title)
    if reason:
        print(f"PR title: {reason}", file=sys.stderr)
        return 1
    print(f"PR title ok: {title}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
