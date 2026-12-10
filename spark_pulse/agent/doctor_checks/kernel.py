"""The kernel: known regressions, and the CMA signature seen with one of them
(#267).

The agent takes one typed ``kernel`` reading (``kernel`` in
``agent/src/executor/checks/diagnose.rs``: the release from
``/proc/sys/kernel/osrelease``, ``/proc/version``, ``CmaTotal``/``CmaFree`` from
``/proc/meminfo``, ``/proc/cmdline`` as words, ``/proc/uptime`` and the KHO
drop-in file) and this module words it against ``known_issues.yaml``. Four
rules run through it:

* A finding says **"known regression" and cites the source**. It never claims a
  cause: the thread this came from does not confirm one, and a table row is
  allowed to say only what its source says.
* Silence is not health. An unreadable ``/proc/meminfo`` is ``unknown``, and a
  kernel with no CMA lines is *not reported*, never a zero.
* The fix is a **decision** (``needs-a-decision``): it needs a reboot, and a
  person chooses between the command-line setting and a kernel rollback. The
  doctor never reboots anything and never rolls a kernel back.
* "Applied, pending reboot" is worked out from the node, not remembered: the
  drop-in file is there and ``/proc/cmdline`` does not carry the word yet.
  After the reboot the word is there and the finding turns ``ok``.

A finding that offers, or has applied, a fix carries it in ``Finding.reading``
(see :func:`fix_of`) so the repair row and the page key on a typed marker, not
on a sentence.
"""

from __future__ import annotations

from dataclasses import replace

from spark_pulse.agent import known_issues
from spark_pulse.agent.doctor_checks.model import (
    NEEDS_DECISION,
    NEEDS_HUMAN,
    NOTHING_TO_DO,
    Check,
    CheckContext,
    Finding,
    Reads,
)

GIB_KB = 1024 * 1024

#: After this long without a reboot the hint is added to a finding that fires.
LONG_UPTIME_SECONDS = 7 * 86400
UPTIME_HINT = " Reported elsewhere: a reboot cleared this after a long uptime."

#: Finding markers (``Finding.reading``): a decision is offered, the fix is
#: written and waits for a reboot, or it is in effect on the running kernel.
OFFERED = "kernel_fix"
PENDING = "kernel_fix_pending"
APPLIED = "kernel_fix_applied"


def marker(state: str, fix: str) -> str:
    return f"{state}:{fix}"


def fix_of(finding: Finding) -> tuple[str, str]:
    """``(state, fix id)`` of a finding's marker, or ``("", "")``."""
    state, _, fix = finding.reading.partition(":")
    if state in (OFFERED, PENDING, APPLIED) and fix in known_issues.FIXES:
        return state, fix
    return "", ""


def human_lines(fix: str, enabled: bool = True, control_node: bool = False) -> str:
    """What a person types, one direction at a time.

    Every command is its own indented line that pastes into a shell on its own
    (see :func:`commands_in`), the change and the reboot are separate steps, and
    the reboot is never chained to anything: it interrupts what the node runs,
    and on the control node it takes the control plane down with it.
    """
    path = known_issues.SNIPPET_FILES[fix]
    if enabled:
        line = known_issues.SNIPPET_LINES[fix]
        steps = [f"echo '{line}' | sudo tee {path}", "sudo update-grub"]
        head = "To apply, run on that machine:"
    else:
        steps = [f"sudo rm -f {path}", "sudo update-grub"]
        head = "To remove it, run on that machine:"
    warning = (
        "Nothing changes until the node restarts, which is a separate step that "
        "interrupts everything running on it"
    )
    if control_node:
        warning += (
            ". This node runs the control plane: the reboot takes the control "
            "plane down until it is back"
        )
    out = [head, *(f"  {s}" for s in steps), warning + ":", "  sudo reboot"]
    return "\n".join(out)


def commands_in(text: str) -> list[str]:
    """The command lines of :func:`human_lines` (the indented ones)."""
    return [line.strip() for line in text.splitlines() if line.startswith("  ")]


def _words(reads: Reads) -> tuple[str, ...]:
    return reads.listing("cmdline")


def _state_of(reads: Reads, fix: str) -> str:
    """What the node says about one fix: ``active`` (its word is on the running
    kernel's command line), ``pending`` (the drop-in is written and the word is
    not on the command line yet) or ``none``."""
    word = known_issues.SNIPPET_WORDS[fix]
    ours = reads.flag("kho_snippet_present") and word in reads.text("kho_snippet")
    if word in _words(reads):
        # Only this tool's own drop-in makes the fix ours to report or remove:
        # a word set by hand (or by another tool) is nobody's to take away.
        return "active" if ours else "outside"
    return "pending" if ours else "none"


def _hint(reads: Reads) -> str:
    uptime = reads.get("uptime_seconds")
    if isinstance(uptime, int) and uptime > LONG_UPTIME_SECONDS:
        return UPTIME_HINT
    return ""


def _status(severity: str) -> str:
    return "broken" if severity == "broken" else "warn"


def _offer(
    check: str, issue: known_issues.KnownIssue, detail: str, reads: Reads
) -> Finding:
    """The finding for a row that fires and is not yet dealt with."""
    hint = _hint(reads)
    if not issue.fix:
        return Finding(
            check,
            _status(issue.severity),
            detail + hint,
            verdict=NEEDS_HUMAN,
            remedy=issue.remedy,
        )
    return Finding(
        check,
        _status(issue.severity),
        detail + hint,
        verdict=NEEDS_DECISION,
        remedy=issue.remedy,
        reading=marker(OFFERED, issue.fix),
    )


def _cmdline_unread(reads: Reads) -> bool:
    """The agent said it could not read ``/proc/cmdline``. An absent flag is an
    older reading, not a failed one."""
    return reads.get("cmdline_read") is False


def _judge(
    check: str, issue: known_issues.KnownIssue, detail: str, reads: Reads
) -> Finding:
    """Settle one firing row against what the node says about its fix."""
    if issue.fix and _cmdline_unread(reads):
        # An empty command line is not a clean one: the node may already run
        # the setting, so nothing is offered until it can be read.
        return Finding(
            check,
            "unknown",
            f"{detail}; /proc/cmdline could not be read, so whether "
            f"{known_issues.SNIPPET_WORDS[issue.fix]} is set is not known and "
            "no fix is offered",
        )
    state = _state_of(reads, issue.fix) if issue.fix else "none"
    if state == "outside":
        word = known_issues.SNIPPET_WORDS[issue.fix]
        return Finding(
            check,
            "ok",
            f"{detail}; {word} is on the kernel command line with no drop-in of "
            "ours: it was set outside Spark Pulse, or its drop-in was removed "
            "and the node has not restarted since, so there is nothing here to "
            "apply or remove",
        )
    if state == "active":
        word = known_issues.SNIPPET_WORDS[issue.fix]
        return Finding(
            check,
            "ok",
            f"{detail}; {word} is on the kernel command line, the setting "
            "reported to clear it",
            reading=marker(APPLIED, issue.fix),
        )
    if state == "pending":
        return Finding(
            check,
            "warn",
            f"{detail}; the setting is applied and waits for a reboot: the "
            "running kernel does not have it yet",
            verdict=NOTHING_TO_DO,
            remedy="restart this node when it is free of work; the doctor never "
            "reboots anything",
            reading=marker(PENDING, issue.fix),
        )
    return _offer(check, issue, detail, reads)


def _read(reads: Reads) -> tuple[str, str] | None:
    release = reads.text("release").strip()
    if not release:
        return None
    return release, reads.text("arch")


# -- kernel-known-issues -----------------------------------------------------


def evaluate_known_issues(reads: Reads, ctx: CheckContext) -> Finding:
    got = _read(reads)
    if got is None:
        return Finding(
            "kernel-known-issues",
            "unknown",
            "the node's kernel release could not be read",
        )
    release, arch = got
    rows = known_issues.matching(release, arch)
    if not rows:
        return Finding(
            "kernel-known-issues",
            "ok",
            f"kernel {release}: no known issue in this release's table",
        )
    judged = []
    for issue in rows:
        detail = (
            f"kernel {release} is a known regression: {issue.title} "
            f"(source: {issue.source})"
        )
        judged.append((issue, _judge("kernel-known-issues", issue, detail, reads)))
    # One finding for the check: the worst of what matched, a row with a fix
    # before one without at the same level, and every other row named in it so
    # none is lost.
    worst = {"broken": 0, "warn": 1, "unknown": 2, "ok": 3}
    judged.sort(key=lambda j: (worst[j[1].status], 0 if j[1].reading else 1))
    first = judged[0][1]
    if len(judged) == 1:
        return first
    others = "; ".join(f"{i.id}: {i.title} (source: {i.source})" for i, _ in judged[1:])
    return replace(first, detail=f"{first.detail}. Also matching: {others}")


# -- cma-signature -----------------------------------------------------------


def evaluate_cma_signature(reads: Reads, ctx: CheckContext) -> Finding:
    got = _read(reads)
    if got is None:
        return Finding(
            "cma-signature", "unknown", "the node's kernel release could not be read"
        )
    release, arch = got
    issue = known_issues.with_signature("cma-total-zero", release, arch)
    if issue is None:
        return Finding(
            "cma-signature",
            "ok",
            "not applicable: this check is for aarch64 NVIDIA kernels, and this "
            f"node runs {arch or 'an unknown architecture'} {release}",
        )
    if not reads.flag("meminfo_read"):
        return Finding("cma-signature", "unknown", "/proc/meminfo could not be read")
    total, free = reads.get("cma_total_kb"), reads.get("cma_free_kb")
    if not isinstance(total, int) or not isinstance(free, int):
        return Finding(
            "cma-signature",
            "ok",
            "this kernel reports no CMA pool in /proc/meminfo, so there is no "
            "signature to look for",
        )
    words = _words(reads)
    fix = issue.fix
    applied = (
        marker(APPLIED, fix)
        if fix
        and known_issues.SNIPPET_WORDS[fix] in words
        and reads.flag("kho_snippet_present")
        else ""
    )
    if not (total == 0 and free >= GIB_KB):
        return Finding(
            "cma-signature",
            "ok",
            f"CmaTotal {total} kB, CmaFree {free // GIB_KB} GiB: not the "
            "signature of the known regression",
            reading=applied,
        )
    detail = (
        f"CmaTotal is 0 kB with {free / GIB_KB:.1f} GiB of CmaFree on kernel "
        f"{release}: the reading of a known regression (source: {issue.source})"
    )
    if _cmdline_unread(reads):
        return Finding(
            "cma-signature",
            "unknown",
            f"{detail}; /proc/cmdline could not be read, so no fix is offered",
        )
    cma_set = next((w for w in words if w.startswith("cma=")), "")
    if cma_set:
        return Finding(
            "cma-signature",
            "ok",
            f"{detail}; the kernel command line sets {cma_set}, so the pool was "
            "chosen on this node",
            reading=applied,
        )
    return _judge("cma-signature", issue, detail, reads)


KERNEL_CHECKS: tuple[Check, ...] = (
    Check("kernel-known-issues", "kernel", "light", "kernel", evaluate_known_issues),
    Check("cma-signature", "kernel", "light", "kernel", evaluate_cma_signature),
)
