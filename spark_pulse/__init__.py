"""Spark Pulse — a control plane for NVIDIA Spark-class clusters."""

__version__ = "0.1.0"

import os as _os

# huggingface_hub (1.32+) may keep a file once in a store shared by every
# repository and link to it, so a model directory stops being a unit that can
# be copied or removed.  Read at import, so it is set here, before anything
# imports the library.  An existing cache keeps its links; nothing is rewritten.
_os.environ["HF_HUB_DISABLE_SHARED_BLOBS"] = "1"
