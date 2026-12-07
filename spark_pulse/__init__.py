"""Spark Pulse — a control plane for NVIDIA Spark-class clusters."""

__version__ = "0.1.0"

import os as _os

# huggingface_hub (1.32+) may keep a file once in a store shared by every
# repository and link to it, so a model directory stops being a unit that can
# be copied or removed.  Read at import, so it is set here, before anything
# imports the library.  An operator's own value wins, however it arrives (the
# shell, a service unit's environment or an --env-file); the app logs a warning at
# startup when it is not "1".  An existing cache keeps its links; nothing is
# rewritten, and the transfer's --copy-unsafe-links and the link-following
# deletion remain the safety net for what the store already holds.
_os.environ.setdefault("HF_HUB_DISABLE_SHARED_BLOBS", "1")


def shared_blobs_warning() -> str | None:
    """The startup warning when the shared blob store is switched back on.

    Reads what ``huggingface_hub`` itself parsed, so the answer is the
    library's, not a second parse of the variable.  A hub older than 1.32 has
    no such store and nothing to warn about.
    """
    from huggingface_hub import constants

    if getattr(constants, "HF_HUB_DISABLE_SHARED_BLOBS", True):
        return None
    return (
        "HF_HUB_DISABLE_SHARED_BLOBS is "
        f"{_os.environ.get('HF_HUB_DISABLE_SHARED_BLOBS')!r} in the environment, "
        "so model downloads may use huggingface_hub's shared blob store and a "
        "model directory will not be self-contained"
    )
