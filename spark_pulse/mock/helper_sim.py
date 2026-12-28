"""The one simulated privileged helper (#249).

Simulation swaps only the transport, so the helper is simulated where the
agent's relay would be: ``MockDockerService.invoke_helper`` and
``get_helper_status`` answer from here. What a node's helper is — whether its
two units are running, stopped, absent, incompatible or refusing — is its
profile's ``helper_units`` (:mod:`spark_pulse.mock.profiles`), overridable per
unit on one service for a test.

What the helper *does* is a table of action handlers. Every later issue that
registers a helper action registers its handler here, in one place, so every
test shows the same helper::

    @simulated_action("WriteKernelKnobs")
    def _write_knobs(request, node):
        ...

``handler(request, node) -> reply``: ``request`` is the decoded request
message; ``node`` is the :class:`~spark_pulse.mock.bootstrap_node.SimulatedNode`
bound to the address with :func:`bind_node` (so a handler can change its files,
units and users), ``None`` at profile level. The reply is the action's reply
message, or a ``Failure``. A request the table does not know answers
``UNSUPPORTED``, and one sent to the wrong unit answers ``UNSUPPORTED`` as the
real helper does; one sent to a unit that is not running fails before it gets
here, exactly as the real agent fails it.
"""

from __future__ import annotations

import contextvars
import hashlib
from dataclasses import dataclass
from typing import Any, Callable

from spark_pulse.agent import helper_pb2, helper_registry
from spark_pulse.agent.bundle import HELPER_PROTOCOL_VERSION

__all__ = [
    "SimContext",
    "bind_node",
    "capabilities_for",
    "current",
    "dispatch",
    "gpu_clock_limit",
    "clock_reduction",
    "node_for",
    "registered",
    "unit_status",
    "reset",
    "simulated_action",
    "stall_summaries_for",
    "unit_facts",
]

Handler = Callable[[Any, Any], Any]

_HANDLERS: dict[str, Handler] = {}

#: Simulated nodes backing an address, so a handler can reach their files.
_nodes: dict[str, Any] = {}


@dataclass(frozen=True)
class SimContext:
    """Which unit and which profile the request in flight is addressed to."""

    unit: int
    profile: Any
    address: str = ""


_context: contextvars.ContextVar[SimContext | None] = contextvars.ContextVar(
    "helper_sim_context", default=None
)


def current() -> SimContext:
    context = _context.get()
    if context is None:
        raise RuntimeError("no simulated helper request is being answered")
    return context


def simulated_action(name: str) -> Callable[[Handler], Handler]:
    """Register the handler for the request message called ``name``."""

    def register(handler: Handler) -> Handler:
        _HANDLERS[name] = handler
        return handler

    return register


def registered() -> list[str]:
    """The request messages the simulated helper answers."""
    return sorted(_HANDLERS)


def bind_node(address: str, node: Any) -> None:
    """Let handlers for ``address`` act on this simulated machine."""
    _nodes[address] = node


def node_for(address: str) -> Any | None:
    return _nodes.get(address)


def reset() -> None:
    _nodes.clear()
    _gpu_clock_limits.clear()


def _platform(profile: Any) -> str:
    """The catalogue's name for the platform a profile's node runs."""
    darwin = profile.platform.startswith("darwin/")
    return helper_registry.DARWIN if darwin else helper_registry.LINUX


def capabilities_for(unit: int, profile: Any) -> list[str]:
    """What a running helper on this unit reports: the profile's list, else
    the capability of every action it hosts that has a handler."""
    if profile.helper_capabilities is not None:
        return list(profile.helper_capabilities)
    name = helper_pb2.Unit.Name(unit)
    capabilities = [
        a.capability
        for a in helper_registry.hosted_by(name, _platform(profile))
        if a.name in _HANDLERS or a.name in ("Hello", "Ping")
    ]
    # The probes are the serve unit's, and are capabilities of their own.
    if name == "SERVE":
        capabilities += list(profile.helper_ebpf)
    return capabilities


_DETAIL = {
    "STOPPED": "nothing is listening on {path}",
    "ABSENT": "{path} does not exist and the helper is not installed",
    "INCOMPATIBLE": "the helper speaks protocol 0, this agent speaks 1",
    "REFUSED": "{path} is not open to this agent's user",
}


def unit_status(unit: str, state: str, profile: Any) -> Any:
    """One unit as its agent reports it: the single place a simulated unit's
    version, digest, capabilities and detail are decided, so ``GetHelperStatus``
    and ``NodeFacts.helper_units`` (which keeps unit, state, version and digest) cannot
    disagree."""
    from spark_pulse.agent import agent_pb2 as pb
    from spark_pulse.version import __version__

    number = helper_pb2.Unit.Value(unit)
    socket = "helper.sock" if unit == "SERVE" else f"{unit.lower()}.sock"
    directory = (
        "spark-pulse-helper" if unit == "SERVE" else f"spark-pulse-{unit.lower()}"
    )
    status = pb.UnitStatus(
        unit=number,
        state=pb.UnitStatus.State.Value(state),
        detail=_DETAIL.get(state, "").format(path=f"/run/{directory}/{socket}"),
    )
    if state in ("RUNNING", "INCOMPATIBLE"):
        status.version = __version__ if state == "RUNNING" else "0.0.1"
        status.binary_sha256 = binary_sha256()
        status.protocol_version = HELPER_PROTOCOL_VERSION if state == "RUNNING" else 0
    if state == "RUNNING":
        status.capabilities.extend(capabilities_for(number, profile))
        status.unavailable.extend(unavailable_for(profile))
        status.update_mode = profile.helper_update_mode
    return status


def unavailable_for(profile: Any) -> list[Any]:
    """What a running helper reports it cannot offer on this machine."""
    return [
        helper_pb2.Unavailable(capability=capability, reason=reason)
        for capability, reason in profile.helper_unavailable
    ]


def unit_facts(profile: Any) -> list[Any]:
    """The ``NodeFacts.helper_units`` a profile's agent would send: unit, state
    version and running digest only (an unnamed unit is ``UNKNOWN``)."""
    from spark_pulse.agent import agent_pb2 as pb

    units = []
    for name in helper_registry.units_on(profile.platform):
        full = unit_status(name, profile.helper_units.get(name, "UNKNOWN"), profile)
        units.append(
            pb.UnitStatus(
                unit=full.unit,
                state=full.state,
                version=full.version,
                binary_sha256=full.binary_sha256,
                update_mode=full.update_mode,
            )
        )
    return units


def binary_sha256() -> str:
    from spark_pulse.version import __version__

    return hashlib.sha256(f"spark-pulse-helper {__version__}".encode()).hexdigest()


def dispatch(
    unit: int,
    request: bytes,
    profile: Any,
    node: Any | None,
    address: str = "",
) -> bytes:
    """Answer one encoded ``HelperRequest`` as the helper in ``unit`` would.

    Returns the encoded ``HelperReply``. A request the unit does not host or
    the table does not know is an ``UNSUPPORTED`` failure, not an exception.
    """
    message = helper_pb2.HelperRequest.FromString(request)
    reply = helper_pb2.HelperReply(id=message.id)
    field = message.WhichOneof("action")
    if field is None:
        reply.failure.CopyFrom(
            helper_pb2.Failure(
                kind=helper_pb2.INVALID_ARGUMENT, detail="the request names no action"
            )
        )
        return reply.SerializeToString()
    declaration = next(a for a in helper_registry.actions() if a.field == field)
    unit_name = helper_pb2.Unit.Name(unit)
    if not declaration.hosted_by(unit_name):
        reply.failure.CopyFrom(
            helper_pb2.Failure(
                kind=helper_pb2.UNSUPPORTED,
                detail=f"{declaration.name} is not hosted by this unit",
            )
        )
        return reply.SerializeToString()
    if not declaration.on(_platform(profile)):
        reply.failure.CopyFrom(
            helper_pb2.Failure(
                kind=helper_pb2.UNSUPPORTED,
                detail=f"{declaration.name} is not an action of this platform",
            )
        )
        return reply.SerializeToString()
    handler = _HANDLERS.get(declaration.name)
    if handler is None:
        reply.failure.CopyFrom(
            helper_pb2.Failure(
                kind=helper_pb2.UNSUPPORTED,
                detail=f"{declaration.name} is not simulated",
            )
        )
        return reply.SerializeToString()
    token = _context.set(SimContext(unit, profile, address))
    try:
        answer = handler(getattr(message, field), node)
    finally:
        _context.reset(token)
    outcomes = helper_pb2.HelperReply.DESCRIPTOR.oneofs_by_name["outcome"].fields
    for member in outcomes:
        if member.message_type is answer.DESCRIPTOR:
            getattr(reply, member.name).CopyFrom(answer)
            break
    else:  # pragma: no cover - a handler returning a message with no outcome
        raise TypeError(f"{type(answer).__name__} is not a HelperReply outcome")
    return reply.SerializeToString()


# ── The handlers this issue registers ────────────────────────────────────────


@simulated_action("Hello")
def _hello(request: Any, node: Any) -> Any:
    from spark_pulse.version import __version__

    context = current()
    return helper_pb2.HelloReply(
        protocol_version=HELPER_PROTOCOL_VERSION,
        helper_version=__version__,
        binary_sha256=binary_sha256(),
        unit=context.unit,
        capabilities=capabilities_for(context.unit, context.profile),
        unavailable=unavailable_for(context.profile),
        update_mode=context.profile.helper_update_mode,
    )


@simulated_action("Ping")
def _ping(request: Any, node: Any) -> Any:
    return helper_pb2.Pong()


@simulated_action("PollEvents")
def _poll_events(request: Any, node: Any) -> Any:
    """The profile's canned events (#255: an OOM kill), numbered from 1."""
    events = helper_pb2.HelperEvents(next_cursor=request.after_cursor, epoch=1)
    # A sensor event (#317) is the GPU sensor's, not this unit's.
    fields = [e for e in current().profile.host_events if e.get("source") != "sensor"]
    for seq, canned in enumerate(fields, start=1):
        if seq <= request.after_cursor or (
            request.max and len(events.events) >= request.max
        ):
            continue
        fields_ = dict(canned)
        detail = fields_.pop("detail", None) or {}
        event = events.events.add(
            source="helper",
            time_unix_ms=fields_.pop("time_unix_ms", 1_700_000_000_000 + seq),
            seq=seq,
            **fields_,
        )
        for key, value in detail.items():
            event.detail[str(key)] = str(value)
        events.next_cursor = seq
    return events


def stall_summaries_for(profile: Any) -> Any:
    """What the simulated ``serve`` unit answers to ``ReadStallSummaries`` (#256):
    the profile's aggregates when its reclaim probe is attached, and otherwise
    no summaries and the reason (the probe's own, when the profile names one)."""
    if "ebpf.reclaim" not in profile.helper_ebpf:
        reason = next(
            (r for c, r in profile.helper_unavailable if c == "ebpf.reclaim"),
            "ebpf.reclaim is not one of this unit's probes",
        )
        return helper_pb2.StallSummaries(unavailable=reason)
    answer = helper_pb2.StallSummaries(window_seconds=60)
    for canned in profile.stall_summaries:
        answer.summaries.add(**canned)
    return answer


@simulated_action("ReadStallSummaries")
def _read_stall_summaries(request: Any, node: Any) -> Any:
    return stall_summaries_for(current().profile)


@simulated_action("UpdateHelper")
def _update_helper(request: Any, node: Any) -> Any:
    from spark_pulse.version import __version__

    return helper_pb2.HelperUpdated(version=__version__, restarting=True)


@simulated_action("WriteKernelKnobs")
def _write_kernel_knobs(request: Any, node: Any) -> Any:
    written = helper_pb2.KnobsWritten(
        drop_caches_written=bool(request.drop_caches),
        compact_memory_written=bool(request.compact_memory),
    )
    if node is not None:
        for knob, value, done in (
            ("drop_caches", str(request.drop_caches), written.drop_caches_written),
            ("compact_memory", "1", written.compact_memory_written),
        ):
            if done:
                path = node.path(f"/proc/sys/vm/{knob}", "root")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(value + "\n")
    return written


# ── The doctor's first repairs (#265) ────────────────────────────────────────


def _failure(kind: int, detail: str) -> Any:
    return helper_pb2.Failure(kind=kind, detail=detail)


def agent_user(node: Any) -> Any | None:
    """The user the simulated node's agent runs as: its one non-root account."""
    if node is None:
        return None
    return next((u for n, u in node.users.items() if n != "root"), None)


@simulated_action("ChownEngineCaches")
def _chown_engine_caches(request: Any, node: Any) -> Any:
    from spark_pulse.agent import helper_rules
    from spark_pulse.mock.bootstrap_node import _foreign_keys_under

    dirs = list(request.dirs)
    if not dirs or len(dirs) > helper_rules.MAX_DIRS:
        return _failure(helper_pb2.INVALID_ARGUMENT, "no directory, or too many")
    for raw in dirs:
        try:
            helper_rules.confine_cache_dir(raw)
        except ValueError as exc:
            return _failure(helper_pb2.INVALID_ARGUMENT, str(exc))
    user = agent_user(node)
    done = helper_pb2.CachesChowned()
    if node is None or user is None:
        return done
    resolved = []
    for raw in dirs:
        walked = node.root
        linked = ""
        for part in node.expand(raw, user.name).strip("/").split("/"):
            walked = walked / part
            if walked.is_symlink():
                linked = part
                break
        if linked:
            done.refused.add(
                dir=raw, reason=f"{linked!r} is a symlink or not a plain directory"
            )
        else:
            resolved.append((raw, walked))
    for raw, walked in resolved:
        if not walked.exists():
            done.missing.append(raw)
            continue
        changed = 0
        for recorded in _foreign_keys_under(node, user.name, raw):
            changed += node.foreign_owned.pop(recorded)
        if changed:
            done.chowned.append(raw)
            done.entries_changed += changed
    return done


@simulated_action("EnableLinger")
def _enable_linger(request: Any, node: Any) -> Any:
    user = agent_user(node)
    if user is None:
        return helper_pb2.LingerEnabled()
    if request.user != user.name:
        return _failure(
            helper_pb2.REFUSED,
            f"lingering is enabled for the agent's own user ({user.name}) only, "
            f"not {request.user!r}",
        )
    if not node.linger_settable:
        return _failure(
            helper_pb2.FAILED,
            "loginctl enable-linger failed: Read-only file system",
        )
    changed = not node.linger.get(user.name)
    node.linger[user.name] = True
    return helper_pb2.LingerEnabled(changed=changed)


@simulated_action("AddAgentUserToGroup")
def _add_agent_user_to_group(request: Any, node: Any) -> Any:
    from spark_pulse.agent import helper_rules

    if request.group != helper_rules.DOCKER_GROUP:
        return _failure(
            helper_pb2.INVALID_ARGUMENT,
            f"only the {helper_rules.DOCKER_GROUP} group, not {request.group!r}",
        )
    user = agent_user(node)
    if user is None:
        return helper_pb2.GroupAdded()
    if request.group in user.groups:
        return helper_pb2.GroupAdded(changed=False)
    # Like `usermod`: the account has it; a running manager does not until it
    # restarts, so the node's docker socket users are left as they are.
    user.groups = user.groups + (request.group,)
    return helper_pb2.GroupAdded(changed=True)


def _restart_gate(node: Any, force: bool) -> tuple[Any, int | None]:
    """The real helper's gate: ``(failure, None)`` when it refuses, else
    ``(None, running)``. A daemon that is down runs nothing, so it restarts
    unforced (a simulated daemon is either answering or down)."""
    if not node.docker_running:
        return None, 0
    running = node.managed_running
    if running == 0 or force:
        return None, running
    return (
        _failure(
            helper_pb2.NEEDS_DECISION,
            f"not restarting Docker: {running} managed container(s) are "
            "running and a restart stops them; decide, then send it forced",
        ),
        None,
    )


@simulated_action("RestartDocker")
def _restart_docker(request: Any, node: Any) -> Any:
    """What the real helper does: ask Docker which managed containers run, and
    refuse (unknown is not "none") unless forced; then restart the daemon."""
    if node is None:
        return helper_pb2.DockerRestarted(managed_running_known=True)
    refusal, running = _restart_gate(node, request.force)
    if refusal is not None:
        return refusal
    node.managed_running = 0
    node.docker_running = True
    node.docker_restarts += 1
    return helper_pb2.DockerRestarted(
        managed_running=running or 0, managed_running_known=running is not None
    )


@simulated_action("RestartUserManager")
def _restart_user_manager(request: Any, node: Any) -> Any:
    user = agent_user(node)
    if user is None:
        return helper_pb2.UserManagerRestarting()
    if request.uid not in (0, user.uid):
        return _failure(
            helper_pb2.INVALID_ARGUMENT,
            f"only the agent's own user manager is restarted (uid {user.uid}), "
            f"not uid {request.uid}",
        )
    node.user_manager_restarts += 1
    # The restarted manager has the groups the account has now.
    if "docker" in user.groups:
        node.docker_socket_users.add(user.name)
    return helper_pb2.UserManagerRestarting(unit=f"user@{user.uid}.service")


@simulated_action("MoveAsideBuildkitDb")
def _move_aside_buildkit_db(request: Any, node: Any) -> Any:
    import time

    if node is None:
        return helper_pb2.BuildkitMoved(managed_running_known=True)
    refusal, running = _restart_gate(node, request.force)
    if refusal is not None:
        return refusal
    source = node.root / "var/lib/docker/buildkit"
    if not source.is_dir() or source.is_symlink():
        return _failure(helper_pb2.FAILED, f"cannot read {source.name}")
    target = source.with_name(f"buildkit.bak-{int(time.time())}")
    source.rename(target)
    node.managed_running = 0
    node.docker_running = True
    node.docker_restarts += 1
    return helper_pb2.BuildkitMoved(
        moved_to="/var/lib/docker/" + target.name,
        managed_running=running or 0,
        managed_running_known=running is not None,
    )


def _tuning_refusal(request: Any, consequential: bool) -> tuple[Any, Any]:
    """The real helper's checks, from the same catalogue it embeds:
    ``(failure, tuning)``. An id outside the catalogue, an advisory one, one
    of the other class and a direction that is not apply or restore are all
    ``INVALID_ARGUMENT``."""
    from spark_pulse.agent import node_tuning

    invalid = helper_pb2.INVALID_ARGUMENT
    if request.direction not in ("apply", "restore"):
        return (
            _failure(
                invalid, f"direction is apply or restore, not {request.direction!r}"
            ),
            None,
        )
    tuning = node_tuning.tuning_for(request.id)
    if tuning is None:
        return _failure(invalid, f"{request.id!r} is not a node tuning"), None
    if tuning.advisory:
        return _failure(invalid, f"{tuning.id} is advisory only"), None
    if tuning.consequential != consequential:
        return (
            _failure(
                invalid,
                f"{tuning.id} is "
                + (
                    "a SetConsequentialTuning, not a SetTuning"
                    if tuning.consequential
                    else "not a consequential tuning: it is a SetTuning"
                ),
            ),
            None,
        )
    return None, tuning


def _change_tuning(request: Any, node: Any, consequential: bool) -> Any:
    """Carry the catalogue's steps out on the simulated node: units that are
    not on it are skipped, as the real helper skips them."""
    import shlex

    from spark_pulse.agent import node_tuning

    refusal, tuning = _tuning_refusal(request, consequential)
    if refusal is not None:
        return refusal
    if node is None:
        return helper_pb2.TuningSet(id=request.id, direction=request.direction)
    build = (
        node_tuning.apply_commands
        if request.direction == "apply"
        else node_tuning.restore_commands
    )
    ran = skipped = 0
    for command in build(tuning):
        argv = shlex.split(command)
        name = argv[-1]
        if argv[0] == node_tuning.SYSTEMCTL:
            verb = argv[1]
            if verb == "set-default":
                node.default_target = name
            else:
                unit = node.system_units.get(name)
                if unit is None:
                    skipped += 1
                    continue
                if verb == "disable":
                    unit.enabled = False
                    unit.active = False
                elif verb == "enable":
                    unit.enabled = True
                    unit.active = True
                elif verb == "stop":
                    unit.active = False
        elif argv[0] == node_tuning.SYSCTL:
            key, _, value = argv[-1].partition("=")
            knob = node.path("/proc/sys/" + key.replace(".", "/"), "root")
            knob.parent.mkdir(parents=True, exist_ok=True)
            knob.write_text(value + "\n")
        elif argv[0] == node_tuning.TEE:
            target = node.path(argv[1], "root")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(node_tuning.tee_input(command) or "")
        elif argv[0] == node_tuning.RM:
            node.path(argv[-1], "root").unlink(missing_ok=True)
        ran += 1
    return helper_pb2.TuningSet(
        id=request.id,
        direction=request.direction,
        steps_run=ran,
        steps_skipped=skipped,
    )


@simulated_action("SetTuning")
def _set_tuning(request: Any, node: Any) -> Any:
    return _change_tuning(request, node, consequential=False)


@simulated_action("SetConsequentialTuning")
def _set_consequential_tuning(request: Any, node: Any) -> Any:
    return _change_tuning(request, node, consequential=True)


@simulated_action("SetTimeSync")
def _set_time_sync(request: Any, node: Any) -> Any:
    """What the real helper does (#270): ``timedatectl set-ntp``, read back. A
    time service that is switched on finds its source, so the clock follows."""
    if node is not None and request.enabled and node.signals.other_time_service:
        return _failure(
            helper_pb2.REFUSED,
            f"{node.signals.other_time_service} is in charge of the clock: not "
            "starting systemd-timesyncd beside it",
        )
    if node is not None:
        node.signals.ntp_enabled = request.enabled
        node.signals.ntp_synchronized = request.enabled
        if request.enabled:
            # Just switched on: it finds its source after a few reads.
            node.signals.ntp_synchronized = False
            node.signals.sync_in_reads = 3
            node.signals.time_service_age = 2
    return helper_pb2.TimeSyncSet(enabled=request.enabled)


# A Mac's three (#532). The real helper reads each setting back; here it took.


@simulated_action("SetGpuWiredLimit")
def _set_gpu_wired_limit(request: Any, node: Any) -> Any:
    memory = current().profile.memory_total_bytes >> 20
    least, most = memory // 2, memory - max(3 * 1024, memory // 8)
    if request.limit_mb and not least <= request.limit_mb <= most:
        return _failure(
            helper_pb2.INVALID_ARGUMENT,
            f"a Mac with {memory} MB takes a limit of {least} to {most} MB, or 0, "
            f"not {request.limit_mb}",
        )
    return helper_pb2.GpuWiredLimitSet(limit_mb=request.limit_mb)


@simulated_action("PurgeCaches")
def _purge_caches(request: Any, node: Any) -> Any:
    return helper_pb2.CachesPurged()


@simulated_action("SetServingPower")
def _set_serving_power(request: Any, node: Any) -> Any:
    return helper_pb2.ServingPowerSet(sleep_minutes=0)


@simulated_action("SamplePowermetrics")
def _sample_powermetrics(request: Any, node: Any) -> Any:
    return helper_pb2.PowermetricsSample(gpu_mhz=1354, gpu_max_mhz=1735)


@simulated_action("SetKernelCmdlineSnippet")
def _set_kernel_cmdline_snippet(request: Any, node: Any) -> Any:
    """What the real helper does (#267): write or remove the fixed GRUB drop-in
    and run ``update-grub``. It never reboots, so ``/proc/cmdline`` is exactly
    as it was: the running kernel gains the word only after a reboot, which a
    test simulates by adding it to the command line."""
    from spark_pulse.mock import node_signals

    if request.id != helper_pb2.KERNEL_SNIPPET_ID_KHO_OFF:
        return _failure(
            helper_pb2.INVALID_ARGUMENT, f"{request.id} is not a snippet it knows"
        )
    changed = True
    if node is not None:
        path = node.path(node_signals.KHO_SNIPPET_PATH, "root")
        before = path.read_text() if path.exists() else None
        wanted = node_signals.KHO_SNIPPET_TEXT if request.enabled else None
        changed = before != wanted
        if wanted is None:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(wanted)
    return helper_pb2.KernelCmdlineSnippetSet(
        id=request.id,
        enabled=request.enabled,
        changed=changed,
        path=node_signals.KHO_SNIPPET_PATH,
    )


#: The graphics clock limit each simulated node holds, by address. The
#: real helper keeps it in a unit file; a node's reading of its own clock is
#: what shows it.
_gpu_clock_limits: dict[str, int] = {}

#: The same bounds the real action holds a request to.
_MIN_CLOCK_MHZ = 1400


def gpu_clock_limit(address: str) -> int:
    """The limit the simulated node at ``address`` holds, 0 for none."""
    return _gpu_clock_limits.get(address, 0)


def clock_reduction(address: str, maximum: int | None) -> float:
    """How far below its maximum the node's graphics clock is held, 0 to 1.

    What a limit does to the figures the simulated node reads: about 36% less
    power, 12 C cooler and 1% slower decode at 2200 of 3003 MHz, which is what
    one user measured on a real GB10 and nothing more.
    """
    limit = gpu_clock_limit(address)
    if not limit or not maximum or limit >= maximum:
        return 0.0
    return 1.0 - limit / maximum


@simulated_action("GetGpuClockLimit")
def _get_gpu_clock_limit(request: Any, node: Any) -> Any:
    context = current()
    limit = gpu_clock_limit(context.address)
    return helper_pb2.GpuClockLimitRead(
        limit_mhz=limit,
        max_mhz=context.profile.gpu_graphics_clock_max_mhz or 0,
        persisted=bool(limit),
        active=bool(limit),
    )


@simulated_action("SetGpuClockLimit")
def _set_gpu_clock_limit(request: Any, node: Any) -> Any:
    context = current()
    maximum = context.profile.gpu_graphics_clock_max_mhz or 0
    wanted = request.max_mhz
    if wanted:
        if "GB10" not in (context.profile.gpu_name or ""):
            return _failure(
                helper_pb2.INVALID_ARGUMENT,
                "this GPU is not a GB10: a limit is only offered there "
                "(removing one is allowed anywhere)",
            )
        if not maximum:
            return _failure(
                helper_pb2.FAILED,
                "the GPU's maximum clock could not be read, so no limit is set",
            )
        if wanted < _MIN_CLOCK_MHZ or wanted > maximum:
            return _failure(
                helper_pb2.INVALID_ARGUMENT,
                f"{wanted} MHz is not a limit this helper sets: 0 for none, or "
                f"{_MIN_CLOCK_MHZ} up to the GPU's maximum of {maximum} MHz",
            )
        _gpu_clock_limits[context.address] = wanted
    else:
        _gpu_clock_limits.pop(context.address, None)
    return helper_pb2.GpuClockLimitSet(
        limit_mhz=wanted, max_mhz=maximum, persisted=bool(wanted), active=bool(wanted)
    )


@simulated_action("SetGpuPersistence")
def _set_gpu_persistence(request: Any, node: Any) -> Any:
    """What the real helper does (#406): the persistence daemon's unit where
    the node has one, else ``nvidia-smi -pm 1``, which a GPU that does not
    report persistence mode refuses."""
    if node is None:
        return helper_pb2.GpuPersistenceSet(
            method="nvidia-persistenced", observed="enabled"
        )
    signals = node.signals

    def observed() -> str:
        if signals.persistence is None:
            return "not_reported"
        return "enabled" if signals.persistence else "disabled"

    def flag() -> Any | None:
        if signals.persistence is None:
            return _failure(
                helper_pb2.FAILED,
                "/usr/bin/nvidia-smi -pm 1 failed: Setting persistence mode is "
                "not supported for GPU.",
            )
        signals.persistence = True
        return None

    unit = node.system_units.get("nvidia-persistenced.service")
    if unit is not None:
        unit.enabled = unit.active = True
        if signals.persistence is not None and signals.daemon_sets_persistence:
            signals.persistence = True
        # Enabling the unit is not the mode being on: read it back, and set it
        # with the flag as well when the daemon left it off.
        flag_run = False
        if observed() == "disabled":
            flag_run = True
            flag()
        return helper_pb2.GpuPersistenceSet(
            method="nvidia-persistenced", observed=observed(), flag_run=flag_run
        )
    refusal = flag()
    if refusal is not None:
        return refusal
    return helper_pb2.GpuPersistenceSet(
        method="nvidia-smi", observed=observed(), flag_run=True
    )


@simulated_action("ConfigureFabricPort")
def _configure_fabric_port(request: Any, node: Any) -> Any:
    """What the real helper does (#306): check every field against what it can
    see itself, name the connection itself, quiet any competing profile, add or
    modify ``spark-pulse-<netdev>``, bring it up.

    The checks mirror ``ConfigureFabricPort::validate`` and ``validate_host``
    in ``helper/src/catalogue.rs``; a failure is ``INVALID_ARGUMENT`` and
    changes nothing. On a simulated machine the profiles, addresses and MTUs
    are the node's own (``nm_profiles``, ``addresses``, ``mtus``), so the
    agent's read-back sees what the helper did.
    """
    import ipaddress
    import re

    def refuse(detail: str) -> Any:
        return helper_pb2.Failure(kind=helper_pb2.INVALID_ARGUMENT, detail=detail)

    netdev = request.netdev
    if not re.fullmatch(r"[A-Za-z0-9_.][A-Za-z0-9_.-]{0,14}", netdev):
        return refuse(f"{netdev!r} is not a network interface name")
    address, _, prefix = request.cidr.partition("/")
    try:
        parsed = ipaddress.IPv4Address(address)
    except ValueError:
        return refuse(f"{address!r} is not an IPv4 address")
    if str(parsed) != address:
        return refuse(f"{address!r} is not written as {parsed}")
    # One or two ASCII digits: no sign, no space, no leading zero.
    if not re.fullmatch(r"[0-9]|[1-9][0-9]", prefix):
        return refuse(f"{prefix!r} is not a prefix length")
    if not 8 <= int(prefix) <= 30:
        return refuse(f"the prefix must be 8 to 30, not {int(prefix)}")
    if (
        parsed.is_unspecified
        or parsed.is_loopback
        or parsed.is_multicast
        or parsed.is_link_local
        or parsed == ipaddress.IPv4Address("255.255.255.255")
    ):
        return refuse(f"{address} is not an address a port can be given")
    host_mask = (1 << (32 - int(prefix))) - 1
    if int(parsed) & host_mask in (0, host_mask):
        return refuse(
            f"{address} is the network or broadcast address of /{prefix}, not a host"
        )
    if not 1500 <= request.mtu <= 9216:
        return refuse(f"the mtu must be 1500 to 9216, not {request.mtu}")
    # What the helper finds is the machine's own: the bound node's profile,
    # not whichever unit the request happened to be addressed through.
    profile = getattr(node, "profile", None) or current().profile
    behind_rdma = [behind for _device, behind in profile.rdma_ports]
    if netdev not in behind_rdma:
        return refuse(
            f"{netdev} is not behind an RDMA device on this host "
            f"(found: {', '.join(behind_rdma) or 'none'})"
        )

    name = f"spark-pulse-{netdev}"
    steps: list[str] = []
    # Our own profile bound to another port is not ours to change: the real
    # helper checks this by uuid before quieting anything, at validation too.
    own = (node.nm_profiles or {}).get(name) if node is not None else None
    if own is not None and own["device"] != netdev:
        return refuse(
            f"the profile {name!r} is bound to {own['device'] or 'no port'!r}, "
            f"not {netdev}; it is not ours to change"
        )
    if request.validate_only:
        return helper_pb2.FabricPortConfigured(connection_name=name)
    if node is not None and node.nm_profiles is not None:
        for other, profile in list(node.nm_profiles.items()):
            if profile["device"] == netdev and other != name:
                profile["autoconnect"] = False
                profile["active"] = False
                steps.append(f"quieted the profile {other!r} on {netdev}")
        known = name in node.nm_profiles
        node.nm_profiles[name] = {
            "device": netdev,
            "autoconnect": True,
            "active": True,
        }
        steps.append(
            f"modified connection {name!r}"
            if known
            else f"added connection {name!r} on {netdev}"
        )
        node.addresses[netdev] = request.cidr
        node.mtus[netdev] = request.mtu
        sysfs = node.path(f"/sys/class/net/{netdev}/mtu", "root")
        sysfs.parent.mkdir(parents=True, exist_ok=True)
        sysfs.write_text(f"{request.mtu}\n")
    else:
        steps.append(f"added connection {name!r} on {netdev}")
    steps.append(f"brought {name!r} up")
    return helper_pb2.FabricPortConfigured(connection_name=name, steps=steps)
