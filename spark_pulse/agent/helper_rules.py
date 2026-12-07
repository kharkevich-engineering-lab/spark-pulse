"""The rules the helper enforces on what a repair may name (#265).

The helper (``helper/src/repairs.rs``) is the authority: it refuses anything
outside these. They are written here too, once, for the two Python callers that
must agree with it: the doctor, which sends only what the helper will accept and
says what it left out, and the simulated helper (``mock/helper_sim.py``), which
answers as the real one does. A test holds this to the Rust cases.
"""

from __future__ import annotations

#: The longest list of directories one ``ChownEngineCaches`` request carries.
MAX_DIRS = 64
MAX_DIR_LEN = 256

CACHE_ROOT = ".cache"
HUB = (".cache", "huggingface", "hub")

#: The only group an agent is added to.
DOCKER_GROUP = "docker"


def confine_cache_dir(raw: str) -> tuple[str, ...]:
    """The components of a ``~/``-relative cache directory, or ``ValueError``.

    It must be ``~/.cache/<something>``: below the agent user's home and below
    ``.cache``, with no empty, ``.`` or ``..`` component. The hub cache (the
    downloaded models) is accepted only named exactly, never as something under
    it. A symlink anywhere along the way is refused by whoever opens the path
    (the helper does, one ``O_NOFOLLOW`` step at a time).
    """
    if len(raw.encode()) > MAX_DIR_LEN:
        raise ValueError(f"a directory is at most {MAX_DIR_LEN} bytes")
    if not raw.startswith("~/"):
        raise ValueError(f"{raw!r} is not a ~/ path under the agent user's home")
    parts = raw[2:].split("/")
    if any(p in ("", ".", "..") for p in parts) or any("\0" in p for p in parts):
        raise ValueError(f"{raw!r} has an empty, `.` or `..` component")
    if parts[0] != CACHE_ROOT or len(parts) < 2:
        raise ValueError(
            f"{raw!r} is not below ~/{CACHE_ROOT}/: only engine caches are repaired here"
        )
    if len(parts) > len(HUB) and tuple(parts[: len(HUB)]) == HUB:
        raise ValueError(
            f"{raw!r} is inside the hub cache, which holds downloaded models: "
            "name ~/.cache/huggingface/hub itself or leave it alone"
        )
    return tuple(parts)


def helper_can_chown(raw: str) -> bool:
    """Whether the helper would accept ``raw`` as an engine cache directory."""
    try:
        confine_cache_dir(raw)
    except ValueError:
        return False
    return True
