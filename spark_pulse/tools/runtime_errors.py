"""The errors a run raises when it cannot be planned or started.

Its own module so the helpers split out of :mod:`native_runtime` (placement
needs it for an exhausted port range) can raise the very class callers catch,
without importing the runtime they were split from.
"""

from __future__ import annotations


class NativeRuntimeError(RuntimeError):
    """A native deployment could not be planned or started."""


class MemoryFitError(NativeRuntimeError):
    """The weights alone are more than a node has.

    A subclass for the same reason as :class:`MissingModelError`: there is
    something to do about it (start the run anyway), and a client that offers
    that needs the figures as a value, apart from the API's own words about
    ``skip_memory_fit``.
    """

    def __init__(self, recipe_id: str, reason: str) -> None:
        self.reason = reason
        super().__init__(
            f"recipe '{recipe_id}' will not fit here by memory: {reason}. "
            "To start it anyway, set skip_memory_fit"
        )


class MissingModelError(NativeRuntimeError):
    """The model a deployment needs is not in the local catalogue.

    A subclass, and not just a message, because this is the one planning
    failure with an obvious next step: fetch the model. Callers that can offer
    that need the model id as a value — parsing it back out of the sentence
    would be a contract nobody wrote down and the first reworded message would
    break it.

    ``model`` is the first repository found missing: the model itself, or,
    when the model is here, a repository the recipe's ``downloads`` names.
    """

    def __init__(self, model: str, message: str = "") -> None:
        self.model = model
        super().__init__(
            message
            or (
                f"model '{model}' is not in the local catalogue; "
                "download it first or deploy with allow_missing_model"
            )
        )
