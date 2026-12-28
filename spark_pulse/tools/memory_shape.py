"""What shape a node's free memory is in, from ``/proc/buddyinfo``.

``MemAvailable`` says how much memory is free. It does not say whether that
memory comes in pieces a GPU can use: on a unified-memory machine (a GB10) the
driver maps the model's weights and KV cache with large pages, and a large page
needs a physically contiguous block under it. A node nine days up can report
18 GiB free with nothing larger than 256 MiB in one piece, and an engine that
starts there gets its weights scattered over small blocks.

The buddy allocator already keeps the answer: for each *order* ``n`` it holds
some number of free blocks of ``page_size << n`` bytes. The agent reports those
counts raw (``BuddyInfo``, summed over every zone), and this module is where
they become a reading — pure, so the node page and the pre-flight say the same
thing about the same numbers.

The threshold is :data:`HUGE_BLOCK_BYTES`, 2 MiB: the smallest block a GPU
large-page mapping is made of, and the figure the "free in blocks of 2 MiB or
more" in the post this is drawn from (and in our own measurements) refers to.
Free memory in this sense is the buddy allocator's free memory only — it
excludes the page cache, which ``MemAvailable`` counts as reclaimable. So
``free_bytes`` here is usually well below ``MemAvailable``, and that gap is
itself the reading: what dropping the caches would add.
"""

from __future__ import annotations

from typing import Any, Iterable

#: The smallest block a GPU large-page mapping is built from.
HUGE_BLOCK_BYTES = 2 * 1024 * 1024

#: Below this share of free memory in blocks of 2 MiB or more, the free memory
#: is shredded: compaction would help, and an engine started now gets small
#: blocks. A first threshold, to be moved by measurement, not by argument.
FRAGMENTED_BELOW_PERCENT = 50.0

#: Too little free memory to say anything about its shape. A node whose page
#: cache holds nearly everything has a few hundred MiB free in whatever shape,
#: and calling that fragmented would be a warning about nothing.
MIN_FREE_BYTES = 1024 * 1024 * 1024


def parse_buddyinfo(text: str) -> list[int]:
    """Free blocks per order, summed over zones — the agent's rule, in Python.

    The pre-flight reads ``/proc/buddyinfo`` through the host probe, as it
    reads ``/proc/meminfo``; this is the same sum ``agent/src/executor/stats.rs``
    makes, so both paths hand :func:`summarize` the same list.
    """
    sums: list[int] = []
    for line in text.splitlines():
        _, sep, rest = line.partition("zone")
        if not sep:
            continue
        fields = rest.split()[1:]
        try:
            counts = [int(field) for field in fields]
        except ValueError:
            continue
        if len(sums) < len(counts):
            sums.extend([0] * (len(counts) - len(sums)))
        for order, count in enumerate(counts):
            sums[order] += count
    return sums


#: The smallest block the GPU driver needs unbroken to build a context. A node
#: failed to start an engine with 17.7 GB free in zone Normal, one block of
#: 1 MiB and nothing larger.
UNBROKEN_BLOCK_BYTES = 1024 * 1024

#: Below this share of zone Normal's free memory in blocks of
#: :data:`UNBROKEN_BLOCK_BYTES` or more, a GPU engine may not start at all.
#: Not measured: two failures with practically none, and healthy nodes with
#: tens of percent. It warns and never blocks.
NO_UNBROKEN_BELOW_PERCENT = 1.0


def parse_zone(text: str, zone: str) -> list[list[int]]:
    """One named zone's free blocks per order, a list per NUMA node.

    The agent's rule (``buddy_zone_nodes``) in Python: zone Normal is where the
    GPU driver's allocations come from, and the sum over zones (or over nodes)
    lets another pool's large blocks hide a Normal with none.
    """
    nodes: dict[str, list[int]] = {}
    for line in text.splitlines():
        head, sep, rest = line.partition("zone")
        fields = rest.split()
        if not sep or not fields or fields[0] != zone:
            continue
        try:
            counts = [int(field) for field in fields[1:]]
        except ValueError:
            continue
        sums = nodes.setdefault(head.strip().rstrip(","), [])
        if len(sums) < len(counts):
            sums.extend([0] * (len(counts) - len(sums)))
        for order, count in enumerate(counts):
            sums[order] += count
    return list(nodes.values())


def _zone(page_size: int, free_blocks: Iterable[int], minimum: int) -> dict[str, Any]:
    free = unbroken = largest = 0
    for order, count in enumerate(int(c) for c in free_blocks):
        size = page_size << order
        free += size * count
        if size >= UNBROKEN_BLOCK_BYTES:
            unbroken += size * count
        if count:
            largest = size
    percent = round(unbroken / free * 100, 1) if free else 0.0
    return {
        "normal_free_bytes": free,
        "normal_unbroken_bytes": unbroken,
        "normal_unbroken_percent": percent,
        "normal_largest_block_bytes": largest,
        "no_unbroken_block": free >= minimum and percent < NO_UNBROKEN_BELOW_PERCENT,
    }


def summarize_zone(
    page_size: int,
    nodes: Iterable[Iterable[int]],
    minimum: int = MIN_FREE_BYTES,
) -> dict[str, Any]:
    """Zone Normal, each NUMA node by itself.

    The node that fails with the most free memory is the one reported; with
    none failing, the one with the most free. ``minimum`` is the free memory
    below which nothing is said (the policy the caller was sent).
    """
    readings = [_zone(page_size, counts, minimum) for counts in nodes]
    if not readings:
        return _zone(page_size, [], minimum)
    return max(readings, key=lambda r: (r["no_unbroken_block"], r["normal_free_bytes"]))


def unbroken_of(page_size: int, free_blocks: Iterable[int]) -> dict[str, Any] | None:
    """Free memory, and how much of it is in blocks of 1 MiB or more.

    Summed over every zone, as the agent reports ``BuddyInfo``: the figure a
    tidy's before and after are given in. ``None`` without a reading.
    """
    counts = [int(c) for c in free_blocks]
    if page_size <= 0 or not counts:
        return None
    reading = _zone(page_size, counts, MIN_FREE_BYTES)
    return {
        "free_bytes": reading["normal_free_bytes"],
        "unbroken_bytes": reading["normal_unbroken_bytes"],
        "unbroken_percent": reading["normal_unbroken_percent"],
        "largest_block_bytes": reading["normal_largest_block_bytes"],
    }


def fold(text: str, page_size: int) -> str:
    """``/proc/buddyinfo`` as compaction leaves it: every block under 2 MiB
    joined into the largest its own zone can hold. The simulated node's tidy."""
    out = []
    for line in text.splitlines():
        head, sep, rest = line.partition("zone")
        fields = rest.split()
        if not sep or len(fields) < 2:
            out.append(line)
            continue
        try:
            counts = [int(f) for f in fields[1:]]
        except ValueError:
            out.append(line)
            continue
        small = 0
        for order, count in enumerate(counts):
            if (page_size << order) < HUGE_BLOCK_BYTES:
                small += count * (page_size << order)
                counts[order] = 0
        # Largest blocks first, and what is left over in smaller ones: a tidy
        # moves free memory, it loses none.
        for order in range(len(counts) - 1, -1, -1):
            blocks, small = divmod(small, page_size << order)
            counts[order] += blocks
        out.append(f"{head}zone {fields[0]:>8} " + " ".join(f"{c:>6}" for c in counts))
    return "\n".join(out) + "\n"


def summarize(page_size: int, free_blocks: Iterable[int]) -> dict[str, Any] | None:
    """The reading: free bytes, how much of it is contiguous, the largest block.

    ``None`` when there is nothing to read (no counts, or no page size), which
    the caller renders as "not reported" rather than as an empty machine.
    """
    counts = [int(c) for c in free_blocks]
    if page_size <= 0 or not counts:
        return None

    free = 0
    contiguous = 0
    largest = 0
    blocks = []
    for order, count in enumerate(counts):
        size = page_size << order
        total = size * count
        free += total
        if size >= HUGE_BLOCK_BYTES:
            contiguous += total
        if count:
            largest = size
        blocks.append({"block_bytes": size, "count": count, "bytes": total})

    percent = round(contiguous / free * 100, 1) if free else 0.0
    return {
        "page_size_bytes": page_size,
        "free_bytes": free,
        "contiguous_bytes": contiguous,
        "contiguous_percent": percent,
        "largest_block_bytes": largest,
        "fragmented": free >= MIN_FREE_BYTES and percent < FRAGMENTED_BELOW_PERCENT,
        "blocks": blocks,
    }


__all__ = [
    "FRAGMENTED_BELOW_PERCENT",
    "HUGE_BLOCK_BYTES",
    "MIN_FREE_BYTES",
    "NO_UNBROKEN_BELOW_PERCENT",
    "UNBROKEN_BLOCK_BYTES",
    "parse_buddyinfo",
    "parse_zone",
    "summarize",
    "summarize_zone",
    "unbroken_of",
    "fold",
]
