"""What planning and starting a run does differently on a Mac (#524).

Three steps of the lifecycle: the engine is an archive to fetch rather than an
image to pull, there is no container to create, and the engine is started as
the job itself rather than by a script inside a container. Everything around
them (the memory gate, the copies, readiness, teardown) is the same code.
"""

from __future__ import annotations

import logging
import re
import shlex
from typing import Any

from spark_pulse import tools
from spark_pulse.tools.backends.docker import images, state
from spark_pulse.tools.docker import ContainerMetadata, PullCancelled
from spark_pulse.tools.events import EventType
from spark_pulse.tools.runtime_errors import NativeRuntimeError

logger = logging.getLogger(__name__)

#: Which backend a Mac's runs say they were made by.
BACKEND_NAME = "launchd"

#: Where the agent keeps engines, under the home of the user it runs as. The
#: path it answers for an engine is the one place that home is told.
_ENGINES = "/Library/Caches/spark-pulse/engines/"
#: The same folder as a node expands it, for asking what room there is.
ENGINES_ON_NODE = "~" + _ENGINES.rstrip("/")


#: The container's home where a path starts, with or without more after it.
_CONTAINER_HOME = re.compile(
    rf"(?<![\w./~-]){re.escape(state.CONTAINER_HOME)}(?:/|(?![\w./-]))"
)


def _name(plan_obj: state.DeployPlan) -> str:
    return f"{plan_obj.engine}-{plan_obj.variant}"


def is_system(artifact: dict[str, Any] | None) -> bool:
    """Whether the engine is part of macOS: nothing to fetch, asked for by name."""
    return (artifact or {}).get("kind") == "system"


def installed_for(service: Any, plan: dict[str, Any]) -> Any:
    """:func:`installed`, asked with a serialised plan (the pre-flight's)."""
    artifact = plan["artifact"]
    if is_system(artifact):
        return service.get_artifact(str(artifact["entry"]), "", "")
    return service.get_artifact(
        f"{plan['engine']}-{plan['variant']}",
        str(artifact["sha256"]),
        str(artifact["entry"]),
    )


def installed(service: Any, plan_obj: state.DeployPlan) -> Any:
    """The engine as the node holds it: ``present`` and the program's ``path``."""
    artifact = plan_obj.artifact or {}
    if is_system(artifact):
        return service.get_artifact(str(artifact["entry"]), "", "")
    return service.get_artifact(
        _name(plan_obj), str(artifact["sha256"]), str(artifact["entry"])
    )


def _at_home(text: str) -> str:
    """A container path of the operator's home, as ``~``; the launch expands it."""
    return _CONTAINER_HOME.sub("~/", text)


def adapt(plan_obj: state.DeployPlan, engine_env: dict[str, str], service: Any) -> None:
    """Turn the plan of a container into the plan of a job, in place.

    ``engine_env`` is what the spec and the recipe set. The rest of a
    container's environment describes the container (its home, its interfaces)
    and is not a Mac's.
    """
    head = plan_obj.head
    try:
        argv = shlex.split(_at_home(head.command))
    except ValueError as exc:
        raise NativeRuntimeError(f"the launch command cannot be read: {exc}") from exc
    if not argv:
        raise NativeRuntimeError("the launch command is empty")
    env = {key: _at_home(value) for key, value in engine_env.items()}
    token = head.container.env.get("HF_TOKEN")
    if token and not is_system(plan_obj.artifact):
        env["HF_TOKEN"] = token
    head.command = shlex.join(argv)
    head.script = ""
    head.model_path = plan_obj.model_path = _at_home(plan_obj.model_path)
    spec = head.container
    spec.env = env
    spec.command = head.command
    spec.mounts, spec.port_mappings, spec.devices = {}, [], []
    spec.cap_add, spec.ulimits = [], {}
    spec.privileged = spec.ipc_host = False
    spec.memory_limit_gb = None
    spec.user = None
    plan_obj.launch_command = head.command
    plan_obj.cache_mounts = []
    plan_obj.compact_before_launch = False
    plan_obj.backend = BACKEND_NAME
    plan_obj.ranks = [
        {**rank, "command": head.command, "env": env, "script": ""}
        for rank in plan_obj.ranks
    ]
    plan_obj.image_size_bytes = int((plan_obj.artifact or {}).get("size") or 0) or None
    try:
        held = installed(service, plan_obj)
        plan_obj.image_present = bool(held.present)
    except Exception as exc:  # noqa: BLE001 — a plan is made of what is known
        logger.debug("could not ask %s for its engine: %s", head.node, exc)
        plan_obj.image_present = False
        plan_obj.warnings.append(
            f"could not ask {head.node} whether it holds the engine: {exc}"
        )
        return
    if plan_obj.image_present:
        return
    if is_system(plan_obj.artifact):
        plan_obj.warnings.append(f"{head.node} cannot run it: {held.reason}")
    else:
        plan_obj.warnings.append(
            f"{plan_obj.engine}/{plan_obj.variant} is not on {head.node} yet; it "
            "is downloaded before the run starts"
        )


def fetch(service: Any, plan_obj: state.DeployPlan, node: str) -> bool:
    """Bring the engine to the node, unless it is there. True when it moved.

    Raises :class:`NativeRuntimeError` with the reason, or
    :class:`PullCancelled` when a stop reached it, as an image pull does.
    """
    if is_system(plan_obj.artifact):
        try:
            held = installed(service, plan_obj)
        except Exception as exc:
            raise NativeRuntimeError(
                f"could not ask {node} whether it can run "
                f"{plan_obj.engine}/{plan_obj.variant}: {exc}"
            ) from exc
        if not held.present:
            raise NativeRuntimeError(f"{node} cannot run it: {held.reason}")
        return False
    try:
        if installed(service, plan_obj).present:
            return False
    except Exception as exc:  # noqa: BLE001 — the fetch says it properly
        logger.debug("could not ask %s for its engine: %s", node, exc)

    dep_id = plan_obj.deployment_id
    artifact = plan_obj.artifact or {}
    label = f"{plan_obj.engine}/{plan_obj.variant}"
    told = {"image_ref": plan_obj.image_ref, "node": node}
    state._update_record(dep_id, status="pulling")
    state.publish_event(
        EventType.IMAGE_PULL_STARTED, dep_id, f"downloading {label} on {node}", told
    )

    def _progress(snapshot: dict[str, Any]) -> None:
        state.touch_progress(dep_id)
        state.publish_event(
            EventType.IMAGE_PULL_PROGRESS,
            dep_id,
            f"downloading {label} on {node}",
            {**told, **snapshot},
        )

    images._register_pull(dep_id)
    try:
        service.fetch_artifact(
            _name(plan_obj),
            str(artifact["url"]),
            str(artifact["sha256"]),
            int(artifact["size"]),
            str(artifact["entry"]),
            progress=_progress,
            cancel=lambda: images._pull_cancel_requested(dep_id),
        )
    except Exception as exc:
        if getattr(exc, "error_type", "") == "DownloadCancelled":
            raise PullCancelled(str(exc)) from exc
        message = f"could not download {label} on {node}: {exc}"
        state.publish_event(EventType.IMAGE_PULL_FAILED, dep_id, message, told)
        raise NativeRuntimeError(message) from exc
    finally:
        images._unregister_pull(dep_id)
    state.publish_event(
        EventType.IMAGE_PULL_COMPLETED, dep_id, f"downloaded {label} on {node}", told
    )
    state._update_record(dep_id, status="starting", image_present=True)
    return True


def _expanded(text: str, home: str) -> str:
    """``text`` with a leading ``~/``, bare or after ``--flag=``, made a path."""
    flag, equals, value = text.partition("=")
    if equals and flag.startswith("-") and value.startswith("~/"):
        return f"{flag}={home}{value[1:]}"
    return home + text[1:] if text.startswith("~/") else text


def launch(service: Any, plan_obj: state.DeployPlan, rank_plan: state.RankPlan) -> None:
    """Start the engine. The command's own program name gives way to the path of
    the one the agent installed; it starts nothing else."""
    engine = installed(service, plan_obj)
    where = rank_plan.node or "this machine"
    if not engine.present:
        raise NativeRuntimeError(f"the engine is no longer on {where}")
    home, under_home, _rest = str(engine.path).rpartition(_ENGINES)
    if is_system(plan_obj.artifact):
        home = "~"  # its answer names no path, so nothing here can expand one
    elif not under_home:
        raise NativeRuntimeError(f"{where} keeps its engines at {engine.path}")
    spec = rank_plan.container
    arguments = shlex.split(rank_plan.command)[1:]
    started = service.run_native(
        spec.name,
        [engine.path, *(_expanded(argument, home) for argument in arguments)],
        {key: _expanded(value, home) for key, value in spec.env.items()},
        ContainerMetadata.from_labels(spec.labels),
    )
    tools.node_events.note_container(
        getattr(started, "id", "") or "", plan_obj.deployment_id
    )
