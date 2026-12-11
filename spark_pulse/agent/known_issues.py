"""The doctor's table of known kernel and driver problems (#267).

``known_issues.yaml`` is data: a later release ships an update without code and
the product never fetches it. This module loads it, holds every row to the shape
``spark_pulse/schemas/known_issues.schema.json`` states (a test validates the
file against that schema; the loader repeats the cheap checks so a runtime
without ``jsonschema`` still refuses a bad row), and answers whether a node's
kernel, architecture and driver match a row.

A row *cites a source and names a regression*; it never claims a cause.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

TABLE = Path(__file__).with_name("known_issues.yaml")

#: The repairs a row may offer, and what each writes. The helper's
#: ``KernelSnippetId`` and the file ``helper/src/kernel.rs`` writes; a test
#: holds the two together.
FIXES = ("kho-off",)
SNIPPET_FILES = {"kho-off": "/etc/default/grub.d/99-zz-kho-off.cfg"}
#: What the human is asked to put in the file (the helper writes the same
#: assignment under two comment lines).
SNIPPET_LINES = {
    "kho-off": 'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT kho=off"'
}
#: The text the helper writes into each file, byte for byte
#: (``KHO_OFF.text`` in ``helper/src/kernel.rs``; a test holds the two equal).
SNIPPET_FILE_TEXT = {
    "kho-off": (
        "# Written by Spark Pulse (SetKernelCmdlineSnippet kho-off).\n"
        "# Remove this file and run update-grub to undo it.\n"
        'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT kho=off"\n'
    )
}
#: The kernel command-line word each snippet adds.
SNIPPET_WORDS = {"kho-off": "kho=off"}

SIGNATURES = ("cma-total-zero",)
SEVERITIES = ("warn", "broken")
ARCHES = ("aarch64", "x86_64")


class KnownIssuesError(ValueError):
    """The table is malformed: a row that cannot be trusted is refused whole."""


@dataclass(frozen=True)
class KnownIssue:
    id: str
    title: str
    kernel: re.Pattern[str]
    severity: str
    source: str
    remedy: str
    arch: str = ""
    driver_min: tuple[int, ...] | None = None
    driver_max: tuple[int, ...] | None = None
    signature: str = ""
    fix: str = ""

    def matches(self, kernel: str, arch: str = "", driver: str = "") -> bool:
        """Whether this row names the node: the kernel regex finds the release,
        the architecture is the row's when it names one, and a driver range is
        met only by a driver that was read (an unread driver matches nothing
        that depends on it)."""
        if not kernel or not self.kernel.search(kernel):
            return False
        if self.arch and arch != self.arch:
            return False
        if self.driver_min is not None or self.driver_max is not None:
            parsed = version_tuple(driver)
            if parsed is None:
                return False
            if self.driver_min is not None and parsed < self.driver_min:
                return False
            if self.driver_max is not None and parsed > self.driver_max:
                return False
        return True


def version_tuple(text: str) -> tuple[int, ...] | None:
    """``580.95.05`` as ``(580, 95, 5)``, or ``None`` for anything else."""
    parts = text.strip().split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def _row(raw: Any, index: int) -> KnownIssue:
    where = f"known issue #{index + 1}"
    if not isinstance(raw, dict):
        raise KnownIssuesError(f"{where} is not a mapping")
    for key in ("id", "title", "match", "severity", "source", "remedy"):
        if key not in raw:
            raise KnownIssuesError(f"{where} has no {key!r}")
    where = f"known issue {raw['id']!r}"
    match = raw["match"]
    if not isinstance(match, dict) or not isinstance(match.get("kernel"), str):
        raise KnownIssuesError(f"{where} has no match.kernel")
    try:
        kernel = re.compile(match["kernel"])
    except re.error as exc:
        raise KnownIssuesError(f"{where}: match.kernel is not a regex: {exc}") from exc
    arch = str(match.get("arch", ""))
    if arch and arch not in ARCHES:
        raise KnownIssuesError(f"{where}: unknown arch {arch!r}")
    driver = match.get("driver") or {}
    low = version_tuple(str(driver["min"])) if "min" in driver else None
    high = version_tuple(str(driver["max"])) if "max" in driver else None
    if ("min" in driver and low is None) or ("max" in driver and high is None):
        raise KnownIssuesError(f"{where}: match.driver is not a version range")
    if raw["severity"] not in SEVERITIES:
        raise KnownIssuesError(f"{where}: unknown severity {raw['severity']!r}")
    if not str(raw["source"]).startswith("https://"):
        raise KnownIssuesError(f"{where}: source must be an https URL")
    fix = str(raw.get("fix", ""))
    if fix and fix not in FIXES:
        raise KnownIssuesError(f"{where}: unknown fix {fix!r}")
    signature = str(raw.get("signature", ""))
    if signature and signature not in SIGNATURES:
        raise KnownIssuesError(f"{where}: unknown signature {signature!r}")
    return KnownIssue(
        id=str(raw["id"]),
        title=str(raw["title"]),
        kernel=kernel,
        severity=raw["severity"],
        source=str(raw["source"]),
        remedy=" ".join(str(raw["remedy"]).split()),
        arch=arch,
        driver_min=low,
        driver_max=high,
        signature=signature,
        fix=fix,
    )


def parse(text: str) -> tuple[KnownIssue, ...]:
    """The rows of one table, or :class:`KnownIssuesError`."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise KnownIssuesError(f"the table is not YAML: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != 1:
        raise KnownIssuesError("the table is not version 1")
    rows = data.get("issues")
    if not isinstance(rows, list) or not rows:
        raise KnownIssuesError("the table has no issues")
    issues = tuple(_row(raw, i) for i, raw in enumerate(rows))
    ids = [i.id for i in issues]
    if len(ids) != len(set(ids)):
        raise KnownIssuesError("two rows share an id")
    return issues


@lru_cache(maxsize=1)
def load() -> tuple[KnownIssue, ...]:
    """The bundled table."""
    return parse(TABLE.read_text(encoding="utf-8"))


def matching(kernel: str, arch: str = "", driver: str = "") -> list[KnownIssue]:
    """Every row that names this kernel, architecture and driver, in table
    order. Rows that need a reading beyond those (a ``signature``) are left to
    their own check."""
    return [i for i in load() if not i.signature and i.matches(kernel, arch, driver)]


def with_signature(
    signature: str, kernel: str, arch: str = "", driver: str = ""
) -> KnownIssue | None:
    """The row that names a signature, when its kernel and architecture fit."""
    for issue in load():
        if issue.signature == signature and issue.matches(kernel, arch, driver):
            return issue
    return None
