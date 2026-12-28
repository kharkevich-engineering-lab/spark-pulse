"""Which nodes an unnamed run takes when the control node may not be used (#277).

Kept out of :mod:`spark_pulse.tools.intent`, which says what a run *is*. The
rule for a run that names no node is here, in one place: the preview, the
pre-flight and the create all take the answer once and name the node, so they
cannot reach different ones. It imports nothing about execution; what the
pre-flight said of each node comes in as :class:`Candidate`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _rank_key(c: Candidate, best_left: int | None) -> tuple:
    """Smaller sorts first. The rule, in one place."""
    left = c.left_bytes if c.left_bytes is not None else -1
    near_best = (
        best_left is None
        or c.left_bytes is None
        or c.left_bytes >= best_left - CLEAR_ROOM_BYTES
    )
    return (
        0 if c.readable and c.fits else 1 if c.readable else 2,
        # With room on both, the node whose memory the driver can use.
        1 if c.broken_memory else 0,
        # Holding the model and image wins unless another has clearly more room.
        0 if (c.ready and near_best) else 1,
        -left,
        0 if c.is_control else 1,
        c.id,
    )


def rank(candidates: list[Candidate]) -> list[Candidate]:
    """The candidates best first: fits, then has-it unless clearly less room,
    then most memory left, then the control node, then the lowest id."""
    fitting = [c.left_bytes for c in candidates if c.readable and c.fits]
    known = [v for v in fitting if v is not None]
    best_left = max(known) if known else None
    return sorted(candidates, key=lambda c: _rank_key(c, best_left))


def _gb(value: int) -> str:
    return f"{value / 1024**3:.0f} GiB"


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
        figure = (
            f"{_gb(c.left_bytes)} left"
            if c.left_bytes is not None
            else "memory unknown"
        )
        lines.append(f"{c.label} ({figure}{': ' + c.why_not if c.why_not else ''})")
    return "no node has room: " + "; ".join(lines)


def choose(
    candidates: list[Candidate], needed: int = 1
) -> tuple[list[Candidate], list[str]]:
    """The ``needed`` nodes to use, and the warnings.

    Raises ``ValueError`` with each node's figure when memory leaves fewer
    than ``needed`` nodes. A node blocked for another reason (a mod, a port)
    is still returned when nothing fits, so the pre-flight reports it in its
    own words. A node that could not be read is used only when no readable
    one fits, and says so.
    """
    ranked = rank(candidates)
    good = [c for c in ranked if c.readable and c.fits]
    warnings: list[str] = []
    picked = good[:needed]
    if len(picked) < needed:
        blocked = [c for c in ranked if c.readable and not c.fits and c.memory_ok]
        picked = picked + blocked[: needed - len(picked)]
    if len(picked) < needed:
        unread = [c for c in ranked if not c.readable]
        take = unread[: needed - len(picked)]
        if len(picked) + len(take) < needed:
            raise ValueError(refusal_for(ranked))
        for c in take:
            warnings.append(
                f"{c.label} could not be read ({c.why_not or 'no answer'}); "
                "it is used because no node that could be read has room"
            )
        picked = picked + take
    # The control node leads when it is among them: rank 0 sits on it.
    picked.sort(key=lambda c: (0 if c.is_control else 1, c.id))
    return picked, warnings
