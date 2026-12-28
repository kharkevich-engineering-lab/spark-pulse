"""Which nodes an unnamed run takes when the control node may not be used (#277).

Kept out of :mod:`spark_pulse.tools.intent`, which says what a run *is*. The
rule for a run that names no node is here, in one place: the preview, the
pre-flight and the create all take the answer once and name the node, so they
cannot reach different ones. It imports nothing about execution; what the
pre-flight said of each node comes in as :class:`Candidate`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from typing import Any


def default_nodes(candidates: list[Any], count: int = 1) -> list[Any]:
    """The ``count`` lowest-id nodes of ``candidates``, in id order."""
    return sorted(candidates, key=lambda n: n.id)[: max(1, count)]


def default_placement(schedulable: list[Any], count: int = 1) -> list[Any]:
    """The nodes an unnamed run lands on, from the registry's schedulable ones.

    The one rule, shared by the planner (``intent._apply_schedulable``) and the
    platform check (``recipe_fit.platforms_of``): only a node with an address
    can be dialled, and of those the lowest ids win.
    """
    return default_nodes([n for n in schedulable if n.address], count)


# ---------------------------------------------------------------------------
# Automatic placement: which node a run that names none goes to.
# ---------------------------------------------------------------------------

#: How much more room another node must have before it beats one that already
#: holds the model and the image. Under this a transfer saved is worth more.
CLEAR_ROOM_BYTES = 16 * 1024**3

#: Room is compared in whole steps of this size. Two idle nodes differ by some
#: megabytes that change between reads; compared exactly, the tie-break below
#: (the control node, then the lowest id) would almost never apply and the
#: answer would flip. Nearly equal is equal.
ROOM_STEP_BYTES = 4 * 1024**3


@dataclass
class Candidate:
    """What the pre-flight said of one node for this run. Pure data.

    ``left_bytes`` is what the planner's memory budget leaves after this run's
    claim (``None``: unknown, never zero). ``readable`` is false when the node
    could not be asked at all, which is different from "does not fit".
    """

    id: str
    label: str
    address: str
    is_control: bool = False
    readable: bool = True
    fits: bool = True
    #: False when what stops it is memory (the others are run-wide or the
    #: node's own, and the pre-flight reports them with its own words).
    memory_ok: bool = True
    #: Its free memory is in pieces too small for the GPU driver (the
    #: pre-flight's memory-shape finding): an engine may not start there.
    broken_memory: bool = False
    #: The model and the image are already there (the pre-flight says ``ready``).
    ready: bool = True
    free_bytes: int | None = None
    left_bytes: int | None = None
    #: Why it does not fit or could not be read, in the pre-flight's words.
    why_not: str = ""
    #: The other runs on the node, by name, for the picker.
    holders: list[str] = field(default_factory=list)
    #: What this run claims on the node, so a claim made since can be taken off.
    claim_bytes: int | None = None
    #: Where that claim came from (``fraction``, ``recipe`` or ``observed``), the
    #: node's total memory, and the room it had before this run's claim: what
    #: :func:`harmonise_claims` needs to judge candidates on one basis.
    claim_source: str = ""
    total_bytes: int | None = None
    room_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def harmonise_claims(candidates: list[Candidate], size_of: Any) -> list[Candidate]:
    """Judge every candidate of one node size on the same claim.

    ``size_of`` maps a node's total memory to the size it is filed under. When
    some candidates of a size were judged by a measurement (``observed``) and
    others by arithmetic, because the measurement was filed under a name only
    one of them found, the others are judged again with the largest
    measurement of their size: claim, room left and whether it fits. A claim
    is only ever raised. Candidates of another size, and any that could not be
    read, are left as they are.
    """
    best: dict[int, int] = {}
    for c in candidates:
        size = size_of(c.total_bytes) if c.readable else None
        if size is not None and c.claim_source == "observed" and c.claim_bytes:
            best[size] = max(best.get(size, 0), int(c.claim_bytes))
    out = []
    for c in candidates:
        size = size_of(c.total_bytes) if c.readable else None
        measured = best.get(size) if size is not None else None
        if (
            measured
            and c.claim_source != "observed"
            and measured > int(c.claim_bytes or 0)
            and c.room_bytes is not None
        ):
            left = c.room_bytes - measured
            c = replace(
                c,
                claim_bytes=measured,
                claim_source="observed",
                left_bytes=left,
                fits=c.fits and left >= 0,
                memory_ok=c.memory_ok and left >= 0,
                why_not=c.why_not
                or (
                    ""
                    if left >= 0
                    else f"a run of this was seen holding {_gb(measured)}"
                ),
            )
        out.append(c)
    return out


def _step(value: int | None) -> int:
    """Room in whole steps. Unknown sorts below every known figure."""
    return -1 if value is None else max(0, value) // ROOM_STEP_BYTES


def _rank_key(c: Candidate, best_step: int | None, prefer: frozenset[str]) -> tuple:
    """Smaller sorts first. The rule, in one place, a total order."""
    step = _step(c.left_bytes)
    # A node the operator was just shown keeps the lead while it is within one
    # step of the best, so a read that moves a few hundred MB across a step's
    # edge does not move the run.
    if best_step is not None and c.id in prefer and step >= best_step - 1:
        step = max(step, best_step)
    near_best = (
        best_step is None
        or c.left_bytes is None
        or step >= best_step - CLEAR_ROOM_BYTES // ROOM_STEP_BYTES
    )
    return (
        0 if c.readable and c.fits else 1 if c.readable else 2,
        # With room on both, the node whose memory the driver can use.
        1 if c.broken_memory else 0,
        # Holding the model and image wins unless another has clearly more room.
        0 if (c.ready and near_best) else 1,
        -step,
        0 if c.is_control else 1,
        c.id,
    )


def rank(
    candidates: list[Candidate], prefer: tuple[str, ...] | list[str] = ()
) -> list[Candidate]:
    """The candidates best first: fits, then has-it unless clearly less room,
    then most room in whole steps, then the control node, then the lowest id.
    ``prefer`` names the node already shown, which keeps the lead within a step."""
    known = [
        _step(c.left_bytes)
        for c in candidates
        if c.readable and c.fits and c.left_bytes is not None
    ]
    best_step = max(known) if known else None
    keep = frozenset(prefer)
    return sorted(candidates, key=lambda c: _rank_key(c, best_step, keep))


def _gb(value: int) -> str:
    """The unit the form shows: ``formatSize``'s one-decimal GB."""
    return f"{value / 1024**3:.1f} GB"


def reason_for(chosen: Candidate, ranked: list[Candidate]) -> str:
    """One line: where it goes and why."""
    parts: list[str] = []
    if chosen.left_bytes is not None:
        parts.append(f"{_gb(chosen.left_bytes)} left after the run")
    elif chosen.free_bytes is not None:
        parts.append(f"{_gb(chosen.free_bytes)} free")
    if chosen.ready:
        parts.append("has the model and the image")
    if len(ranked) == 1 or not parts:
        parts.append("the only node it fits")
    line = f"{chosen.label}: " + ", ".join(parts)
    skipped = [
        c.label
        for c in ranked
        if c is not chosen and c.broken_memory and c.readable and c.fits
    ]
    if skipped and not chosen.broken_memory:
        line += (
            f"; {', '.join(skipped)} skipped: its free memory is in pieces "
            "too small for the GPU driver"
        )
    if chosen.broken_memory:
        line += "; its free memory is in pieces too small for the GPU driver"
    return line


def refusal_for(ranked: list[Candidate]) -> str:
    """Why it fits nowhere, with each node's figure."""
    lines = []
    for c in ranked:
        if c.readable and c.left_bytes is not None and c.left_bytes < 0:
            lines.append(f"{c.label} is {_gb(-c.left_bytes)} short")
            continue
        figure = (
            "could not be read"
            if not c.readable
            else (
                f"{_gb(c.left_bytes)} left"
                if c.left_bytes is not None
                else "memory unknown"
            )
        )
        lines.append(f"{c.label} ({figure}{': ' + c.why_not if c.why_not else ''})")
    return "no node has room: " + "; ".join(lines)


def choose(
    candidates: list[Candidate],
    needed: int = 1,
    prefer: tuple[str, ...] | list[str] = (),
) -> tuple[list[Candidate], list[str]]:
    """The ``needed`` nodes to use, and the warnings.

    Raises ``ValueError`` with each node's figure when memory leaves fewer
    than ``needed`` nodes, and an unreadable one is named as such: a node
    nobody could ask is never the way out of a refusal. A node blocked for
    another reason (a mod, a port) is still returned when nothing fits, so the
    pre-flight reports it in its own words. When no node at all could be read,
    the first by the rule is used, with a warning.
    """
    ranked = rank(candidates, prefer)
    good = [c for c in ranked if c.readable and c.fits]
    warnings: list[str] = []
    picked = good[:needed]
    if len(picked) < needed:
        blocked = [c for c in ranked if c.readable and not c.fits and c.memory_ok]
        picked = picked + blocked[: needed - len(picked)]
    if len(picked) < needed:
        if any(c.readable for c in ranked):
            raise ValueError(refusal_for(ranked))
        take = [c for c in ranked if not c.readable][: needed - len(picked)]
        if len(picked) + len(take) < needed:
            raise ValueError(refusal_for(ranked))
        for c in take:
            warnings.append(
                f"{c.label} could not be read ({c.why_not or 'no answer'}); "
                "it is used because no node could be read"
            )
        picked = picked + take
    # The control node leads when it is among them: rank 0 sits on it.
    picked.sort(key=lambda c: (0 if c.is_control else 1, c.id))
    return picked, warnings


def without_claims(
    candidates: list[Candidate], claimed: dict[str, int]
) -> list[Candidate]:
    """The candidates as they would read with ``claimed`` bytes (by node id)
    taken from each node since they were read. Pure; a node whose room goes
    below nothing no longer fits."""
    out = []
    for c in candidates:
        taken = claimed.get(c.id, 0)
        if not taken or c.left_bytes is None:
            out.append(c)
            continue
        left = c.left_bytes - taken
        out.append(
            replace(c, left_bytes=left, fits=c.fits and left >= 0) if c.readable else c
        )
    return out
