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
# Process-wide: every child process inherits it, and so does anything else in
# this interpreter that uses the hub.
_os.environ.setdefault("HF_HUB_DISABLE_SHARED_BLOBS", "1")


def shared_blobs_warning() -> str | None:
    """The startup warning when the shared blob store is switched back on."""
    from huggingface_hub import constants

    if constants.HF_HUB_DISABLE_SHARED_BLOBS:
        return None
    return (
        "huggingface_hub reads HF_HUB_DISABLE_SHARED_BLOBS as false, so model "
        "downloads may use its shared blob store and a model directory will not "
        "be self-contained: either huggingface_hub was imported before "
        "spark_pulse set the variable, or the operator set it falsy"
    )
