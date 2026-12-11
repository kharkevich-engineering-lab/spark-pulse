"""Comparing helper versions: the doctor's reading of what a node runs.

The install itself is the agent's (``spark-pulse-agent install-helper``, which
makes the same comparison in Rust); this is the half the control plane still
needs, to say that a node's helper is newer than the one shipped. Versions are
whole tokens, semver or PEP 440, and are compared **from files, never by
running a binary**.
"""

from __future__ import annotations

import re

__all__ = ["parse_version", "refuses_downgrade"]

_VERSION = re.compile(
    r"v?(\d+(?:\.\d+)*)"
    r"(?:(?:\.|-)?(dev|alpha|a|beta|b|rc|c|preview|pre)(?:[.\-]?(\d+))?)?"
    r"(?:\+[0-9A-Za-z.\-]+)?",
    re.IGNORECASE,
)
#: The longest run of digits a part may carry: the agent's installer reads them
#: as ``u64`` and reads anything above as not a version, so this side does too,
#: and the two downgrade rules cannot disagree about a huge one.
_MAX_PART = 2**64 - 1
_MAX_DIGITS = len(str(_MAX_PART))
# PEP 440's order: dev < a < b < rc < the release itself.
_PHASES = {
    "dev": 0,
    "a": 1,
    "alpha": 1,
    "b": 2,
    "beta": 2,
    "c": 3,
    "rc": 3,
    "pre": 3,
    "preview": 3,
}


def parse_version(text: str) -> tuple[tuple[int, ...], tuple[int, int]] | None:
    """``(numbers, phase)`` of the first whitespace-separated field of ``text``
    that is a whole version (``spark-pulse-helper 2.9.1`` reads ``2.9.1``;
    text after it is ignored), semver or PEP 440, or ``None`` when no field
    is: a field with something after the numbers that is not a known
    pre-release is not read as a release. ``2.6.0.dev3``, ``2.6.0rc1`` and
    ``2.6.0-rc.1`` are pre-releases, phase ``(0, 3)``, ``(3, 1)`` and
    ``(3, 1)``; a release is ``(4, 0)``, above every one of them."""
    for word in (text or "").split():
        found = _VERSION.fullmatch(word)
        if found:
            break
    else:
        return None
    runs = [*found.group(1).split("."), found.group(3) or "0"]
    # By length first: ``int()`` of a very long digit run is slow, and past
    # 4300 digits it raises.
    if any(len(run.lstrip("0")) > _MAX_DIGITS for run in runs):
        return None
    *parts, last = (int(run) for run in runs)
    if max(parts + [last]) > _MAX_PART:
        return None
    numbers, counter = tuple(parts), last
    if not found.group(2):
        return numbers, (4, 0)
    return numbers, (_PHASES[found.group(2).lower()], counter)


def refuses_downgrade(installed_line: str, shipped: str) -> bool:
    """Whether replacing ``installed_line`` with ``shipped`` would go
    backwards. Numbers are padded to one length, so ``2.9`` and ``2.9.0`` are
    the same version, and a pre-release is below its release. Unknown either
    side is never a refusal."""
    have, want = parse_version(installed_line), parse_version(shipped)
    if not (have and want):
        return False
    width = max(len(have[0]), len(want[0]))

    def padded(v: tuple[tuple[int, ...], tuple[int, int]]):
        return v[0] + (0,) * (width - len(v[0])), v[1]

    return padded(have) > padded(want)
