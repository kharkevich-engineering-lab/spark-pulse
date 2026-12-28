from google.protobuf import descriptor_pb2 as _descriptor_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class Unit(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    UNIT_UNSPECIFIED: _ClassVar[Unit]
    SERVE: _ClassVar[Unit]
    ACTIONS: _ClassVar[Unit]
    CACHES: _ClassVar[Unit]

class Platform(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    LINUX: _ClassVar[Platform]
    DARWIN: _ClassVar[Platform]
    ANY_PLATFORM: _ClassVar[Platform]

class FailureKind(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    FAILURE_KIND_UNSPECIFIED: _ClassVar[FailureKind]
    INVALID_ARGUMENT: _ClassVar[FailureKind]
    REFUSED: _ClassVar[FailureKind]
    UNSUPPORTED: _ClassVar[FailureKind]
    FAILED: _ClassVar[FailureKind]
    PARTIAL: _ClassVar[FailureKind]
    NEEDS_DECISION: _ClassVar[FailureKind]

class KernelSnippetId(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    KERNEL_SNIPPET_ID_UNSPECIFIED: _ClassVar[KernelSnippetId]
    KERNEL_SNIPPET_ID_KHO_OFF: _ClassVar[KernelSnippetId]
UNIT_UNSPECIFIED: Unit
SERVE: Unit
ACTIONS: Unit
CACHES: Unit
LINUX: Platform
DARWIN: Platform
ANY_PLATFORM: Platform
FAILURE_KIND_UNSPECIFIED: FailureKind
INVALID_ARGUMENT: FailureKind
REFUSED: FailureKind
UNSUPPORTED: FailureKind
FAILED: FailureKind
PARTIAL: FailureKind
NEEDS_DECISION: FailureKind
KERNEL_SNIPPET_ID_UNSPECIFIED: KernelSnippetId
KERNEL_SNIPPET_ID_KHO_OFF: KernelSnippetId
ACTION_FIELD_NUMBER: _ClassVar[int]
action: _descriptor.FieldDescriptor

class ActionSpec(_message.Message):
    __slots__ = ("capability", "unit", "capabilities", "write_paths", "disruptive", "platform", "timeout_seconds")
    CAPABILITY_FIELD_NUMBER: _ClassVar[int]
    UNIT_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    WRITE_PATHS_FIELD_NUMBER: _ClassVar[int]
    DISRUPTIVE_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_SECONDS_FIELD_NUMBER: _ClassVar[int]
    capability: str
    unit: Unit
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    write_paths: _containers.RepeatedScalarFieldContainer[str]
    disruptive: bool
    platform: Platform
    timeout_seconds: int
    def __init__(self, capability: _Optional[str] = ..., unit: _Optional[_Union[Unit, str]] = ..., capabilities: _Optional[_Iterable[str]] = ..., write_paths: _Optional[_Iterable[str]] = ..., disruptive: _Optional[bool] = ..., platform: _Optional[_Union[Platform, str]] = ..., timeout_seconds: _Optional[int] = ...) -> None: ...

class HelperRequest(_message.Message):
    __slots__ = ("id", "hello", "ping", "poll_events", "write_kernel_knobs", "update_helper", "chown_engine_caches", "enable_linger", "add_agent_user_to_group", "restart_docker", "restart_user_manager", "move_aside_buildkit_db", "set_tuning", "set_consequential_tuning", "set_gpu_persistence", "set_time_sync", "set_kernel_cmdline_snippet", "set_gpu_clock_limit", "get_gpu_clock_limit", "set_gpu_wired_limit", "purge_caches", "set_serving_power", "sample_powermetrics", "configure_fabric_port", "read_stall_summaries")
    ID_FIELD_NUMBER: _ClassVar[int]
    HELLO_FIELD_NUMBER: _ClassVar[int]
    PING_FIELD_NUMBER: _ClassVar[int]
    POLL_EVENTS_FIELD_NUMBER: _ClassVar[int]
    WRITE_KERNEL_KNOBS_FIELD_NUMBER: _ClassVar[int]
    UPDATE_HELPER_FIELD_NUMBER: _ClassVar[int]
    CHOWN_ENGINE_CACHES_FIELD_NUMBER: _ClassVar[int]
    ENABLE_LINGER_FIELD_NUMBER: _ClassVar[int]
    ADD_AGENT_USER_TO_GROUP_FIELD_NUMBER: _ClassVar[int]
    RESTART_DOCKER_FIELD_NUMBER: _ClassVar[int]
    RESTART_USER_MANAGER_FIELD_NUMBER: _ClassVar[int]
    MOVE_ASIDE_BUILDKIT_DB_FIELD_NUMBER: _ClassVar[int]
    SET_TUNING_FIELD_NUMBER: _ClassVar[int]
    SET_CONSEQUENTIAL_TUNING_FIELD_NUMBER: _ClassVar[int]
    SET_GPU_PERSISTENCE_FIELD_NUMBER: _ClassVar[int]
    SET_TIME_SYNC_FIELD_NUMBER: _ClassVar[int]
    SET_KERNEL_CMDLINE_SNIPPET_FIELD_NUMBER: _ClassVar[int]
    SET_GPU_CLOCK_LIMIT_FIELD_NUMBER: _ClassVar[int]
    GET_GPU_CLOCK_LIMIT_FIELD_NUMBER: _ClassVar[int]
    SET_GPU_WIRED_LIMIT_FIELD_NUMBER: _ClassVar[int]
    PURGE_CACHES_FIELD_NUMBER: _ClassVar[int]
    SET_SERVING_POWER_FIELD_NUMBER: _ClassVar[int]
    SAMPLE_POWERMETRICS_FIELD_NUMBER: _ClassVar[int]
    CONFIGURE_FABRIC_PORT_FIELD_NUMBER: _ClassVar[int]
    READ_STALL_SUMMARIES_FIELD_NUMBER: _ClassVar[int]
    id: int
    hello: Hello
    ping: Ping
    poll_events: PollEvents
    write_kernel_knobs: WriteKernelKnobs
    update_helper: UpdateHelper
    chown_engine_caches: ChownEngineCaches
    enable_linger: EnableLinger
    add_agent_user_to_group: AddAgentUserToGroup
    restart_docker: RestartDocker
    restart_user_manager: RestartUserManager
    move_aside_buildkit_db: MoveAsideBuildkitDb
    set_tuning: SetTuning
    set_consequential_tuning: SetConsequentialTuning
    set_gpu_persistence: SetGpuPersistence
    set_time_sync: SetTimeSync
    set_kernel_cmdline_snippet: SetKernelCmdlineSnippet
    set_gpu_clock_limit: SetGpuClockLimit
    get_gpu_clock_limit: GetGpuClockLimit
    set_gpu_wired_limit: SetGpuWiredLimit
    purge_caches: PurgeCaches
    set_serving_power: SetServingPower
    sample_powermetrics: SamplePowermetrics
    configure_fabric_port: ConfigureFabricPort
    read_stall_summaries: ReadStallSummaries
    def __init__(self, id: _Optional[int] = ..., hello: _Optional[_Union[Hello, _Mapping]] = ..., ping: _Optional[_Union[Ping, _Mapping]] = ..., poll_events: _Optional[_Union[PollEvents, _Mapping]] = ..., write_kernel_knobs: _Optional[_Union[WriteKernelKnobs, _Mapping]] = ..., update_helper: _Optional[_Union[UpdateHelper, _Mapping]] = ..., chown_engine_caches: _Optional[_Union[ChownEngineCaches, _Mapping]] = ..., enable_linger: _Optional[_Union[EnableLinger, _Mapping]] = ..., add_agent_user_to_group: _Optional[_Union[AddAgentUserToGroup, _Mapping]] = ..., restart_docker: _Optional[_Union[RestartDocker, _Mapping]] = ..., restart_user_manager: _Optional[_Union[RestartUserManager, _Mapping]] = ..., move_aside_buildkit_db: _Optional[_Union[MoveAsideBuildkitDb, _Mapping]] = ..., set_tuning: _Optional[_Union[SetTuning, _Mapping]] = ..., set_consequential_tuning: _Optional[_Union[SetConsequentialTuning, _Mapping]] = ..., set_gpu_persistence: _Optional[_Union[SetGpuPersistence, _Mapping]] = ..., set_time_sync: _Optional[_Union[SetTimeSync, _Mapping]] = ..., set_kernel_cmdline_snippet: _Optional[_Union[SetKernelCmdlineSnippet, _Mapping]] = ..., set_gpu_clock_limit: _Optional[_Union[SetGpuClockLimit, _Mapping]] = ..., get_gpu_clock_limit: _Optional[_Union[GetGpuClockLimit, _Mapping]] = ..., set_gpu_wired_limit: _Optional[_Union[SetGpuWiredLimit, _Mapping]] = ..., purge_caches: _Optional[_Union[PurgeCaches, _Mapping]] = ..., set_serving_power: _Optional[_Union[SetServingPower, _Mapping]] = ..., sample_powermetrics: _Optional[_Union[SamplePowermetrics, _Mapping]] = ..., configure_fabric_port: _Optional[_Union[ConfigureFabricPort, _Mapping]] = ..., read_stall_summaries: _Optional[_Union[ReadStallSummaries, _Mapping]] = ...) -> None: ...

class HelperReply(_message.Message):
    __slots__ = ("id", "failure", "hello", "pong", "events", "knobs", "updated", "caches_chowned", "linger_enabled", "group_added", "docker_restarted", "user_manager_restarting", "buildkit_moved", "tuning_set", "gpu_persistence_set", "time_sync_set", "kernel_cmdline_snippet_set", "gpu_clock_limit_set", "gpu_clock_limit_read", "gpu_wired_limit_set", "caches_purged", "serving_power_set", "powermetrics_sample", "fabric_port", "stalls")
    ID_FIELD_NUMBER: _ClassVar[int]
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    HELLO_FIELD_NUMBER: _ClassVar[int]
    PONG_FIELD_NUMBER: _ClassVar[int]
    EVENTS_FIELD_NUMBER: _ClassVar[int]
    KNOBS_FIELD_NUMBER: _ClassVar[int]
    UPDATED_FIELD_NUMBER: _ClassVar[int]
    CACHES_CHOWNED_FIELD_NUMBER: _ClassVar[int]
    LINGER_ENABLED_FIELD_NUMBER: _ClassVar[int]
    GROUP_ADDED_FIELD_NUMBER: _ClassVar[int]
    DOCKER_RESTARTED_FIELD_NUMBER: _ClassVar[int]
    USER_MANAGER_RESTARTING_FIELD_NUMBER: _ClassVar[int]
    BUILDKIT_MOVED_FIELD_NUMBER: _ClassVar[int]
    TUNING_SET_FIELD_NUMBER: _ClassVar[int]
    GPU_PERSISTENCE_SET_FIELD_NUMBER: _ClassVar[int]
    TIME_SYNC_SET_FIELD_NUMBER: _ClassVar[int]
    KERNEL_CMDLINE_SNIPPET_SET_FIELD_NUMBER: _ClassVar[int]
    GPU_CLOCK_LIMIT_SET_FIELD_NUMBER: _ClassVar[int]
    GPU_CLOCK_LIMIT_READ_FIELD_NUMBER: _ClassVar[int]
    GPU_WIRED_LIMIT_SET_FIELD_NUMBER: _ClassVar[int]
    CACHES_PURGED_FIELD_NUMBER: _ClassVar[int]
    SERVING_POWER_SET_FIELD_NUMBER: _ClassVar[int]
    POWERMETRICS_SAMPLE_FIELD_NUMBER: _ClassVar[int]
    FABRIC_PORT_FIELD_NUMBER: _ClassVar[int]
    STALLS_FIELD_NUMBER: _ClassVar[int]
    id: int
    failure: Failure
    hello: HelloReply
    pong: Pong
    events: HelperEvents
    knobs: KnobsWritten
    updated: HelperUpdated
    caches_chowned: CachesChowned
    linger_enabled: LingerEnabled
    group_added: GroupAdded
    docker_restarted: DockerRestarted
    user_manager_restarting: UserManagerRestarting
    buildkit_moved: BuildkitMoved
    tuning_set: TuningSet
    gpu_persistence_set: GpuPersistenceSet
    time_sync_set: TimeSyncSet
    kernel_cmdline_snippet_set: KernelCmdlineSnippetSet
    gpu_clock_limit_set: GpuClockLimitSet
    gpu_clock_limit_read: GpuClockLimitRead
    gpu_wired_limit_set: GpuWiredLimitSet
    caches_purged: CachesPurged
    serving_power_set: ServingPowerSet
    powermetrics_sample: PowermetricsSample
    fabric_port: FabricPortConfigured
    stalls: StallSummaries
    def __init__(self, id: _Optional[int] = ..., failure: _Optional[_Union[Failure, _Mapping]] = ..., hello: _Optional[_Union[HelloReply, _Mapping]] = ..., pong: _Optional[_Union[Pong, _Mapping]] = ..., events: _Optional[_Union[HelperEvents, _Mapping]] = ..., knobs: _Optional[_Union[KnobsWritten, _Mapping]] = ..., updated: _Optional[_Union[HelperUpdated, _Mapping]] = ..., caches_chowned: _Optional[_Union[CachesChowned, _Mapping]] = ..., linger_enabled: _Optional[_Union[LingerEnabled, _Mapping]] = ..., group_added: _Optional[_Union[GroupAdded, _Mapping]] = ..., docker_restarted: _Optional[_Union[DockerRestarted, _Mapping]] = ..., user_manager_restarting: _Optional[_Union[UserManagerRestarting, _Mapping]] = ..., buildkit_moved: _Optional[_Union[BuildkitMoved, _Mapping]] = ..., tuning_set: _Optional[_Union[TuningSet, _Mapping]] = ..., gpu_persistence_set: _Optional[_Union[GpuPersistenceSet, _Mapping]] = ..., time_sync_set: _Optional[_Union[TimeSyncSet, _Mapping]] = ..., kernel_cmdline_snippet_set: _Optional[_Union[KernelCmdlineSnippetSet, _Mapping]] = ..., gpu_clock_limit_set: _Optional[_Union[GpuClockLimitSet, _Mapping]] = ..., gpu_clock_limit_read: _Optional[_Union[GpuClockLimitRead, _Mapping]] = ..., gpu_wired_limit_set: _Optional[_Union[GpuWiredLimitSet, _Mapping]] = ..., caches_purged: _Optional[_Union[CachesPurged, _Mapping]] = ..., serving_power_set: _Optional[_Union[ServingPowerSet, _Mapping]] = ..., powermetrics_sample: _Optional[_Union[PowermetricsSample, _Mapping]] = ..., fabric_port: _Optional[_Union[FabricPortConfigured, _Mapping]] = ..., stalls: _Optional[_Union[StallSummaries, _Mapping]] = ...) -> None: ...

class Hello(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class HelloReply(_message.Message):
    __slots__ = ("protocol_version", "helper_version", "binary_sha256", "unit", "capabilities", "unavailable", "update_mode")
    PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    HELPER_VERSION_FIELD_NUMBER: _ClassVar[int]
    BINARY_SHA256_FIELD_NUMBER: _ClassVar[int]
    UNIT_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    UNAVAILABLE_FIELD_NUMBER: _ClassVar[int]
    UPDATE_MODE_FIELD_NUMBER: _ClassVar[int]
    protocol_version: int
    helper_version: str
    binary_sha256: str
    unit: Unit
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    unavailable: _containers.RepeatedCompositeFieldContainer[Unavailable]
    update_mode: str
    def __init__(self, protocol_version: _Optional[int] = ..., helper_version: _Optional[str] = ..., binary_sha256: _Optional[str] = ..., unit: _Optional[_Union[Unit, str]] = ..., capabilities: _Optional[_Iterable[str]] = ..., unavailable: _Optional[_Iterable[_Union[Unavailable, _Mapping]]] = ..., update_mode: _Optional[str] = ...) -> None: ...

class Unavailable(_message.Message):
    __slots__ = ("capability", "reason")
    CAPABILITY_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    capability: str
    reason: str
    def __init__(self, capability: _Optional[str] = ..., reason: _Optional[str] = ...) -> None: ...

class Ping(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class Pong(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class Failure(_message.Message):
    __slots__ = ("kind", "detail")
    KIND_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    kind: FailureKind
    detail: str
    def __init__(self, kind: _Optional[_Union[FailureKind, str]] = ..., detail: _Optional[str] = ...) -> None: ...

class HostEvent(_message.Message):
    __slots__ = ("time_unix_ms", "source", "kind", "severity", "pid", "comm", "container_id", "cgroup_id", "detail", "seq")
    class DetailEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    TIME_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    SEVERITY_FIELD_NUMBER: _ClassVar[int]
    PID_FIELD_NUMBER: _ClassVar[int]
    COMM_FIELD_NUMBER: _ClassVar[int]
    CONTAINER_ID_FIELD_NUMBER: _ClassVar[int]
    CGROUP_ID_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    SEQ_FIELD_NUMBER: _ClassVar[int]
    time_unix_ms: int
    source: str
    kind: str
    severity: int
    pid: int
    comm: str
    container_id: str
    cgroup_id: int
    detail: _containers.ScalarMap[str, str]
    seq: int
    def __init__(self, time_unix_ms: _Optional[int] = ..., source: _Optional[str] = ..., kind: _Optional[str] = ..., severity: _Optional[int] = ..., pid: _Optional[int] = ..., comm: _Optional[str] = ..., container_id: _Optional[str] = ..., cgroup_id: _Optional[int] = ..., detail: _Optional[_Mapping[str, str]] = ..., seq: _Optional[int] = ...) -> None: ...

class PollEvents(_message.Message):
    __slots__ = ("after_cursor", "max")
    AFTER_CURSOR_FIELD_NUMBER: _ClassVar[int]
    MAX_FIELD_NUMBER: _ClassVar[int]
    after_cursor: int
    max: int
    def __init__(self, after_cursor: _Optional[int] = ..., max: _Optional[int] = ...) -> None: ...

class ReadStallSummaries(_message.Message):
    __slots__ = ("stall_event_ms",)
    STALL_EVENT_MS_FIELD_NUMBER: _ClassVar[int]
    stall_event_ms: int
    def __init__(self, stall_event_ms: _Optional[int] = ...) -> None: ...

class StallSummaries(_message.Message):
    __slots__ = ("summaries", "window_seconds", "unavailable", "compaction_unavailable", "degraded")
    SUMMARIES_FIELD_NUMBER: _ClassVar[int]
    WINDOW_SECONDS_FIELD_NUMBER: _ClassVar[int]
    UNAVAILABLE_FIELD_NUMBER: _ClassVar[int]
    COMPACTION_UNAVAILABLE_FIELD_NUMBER: _ClassVar[int]
    DEGRADED_FIELD_NUMBER: _ClassVar[int]
    summaries: _containers.RepeatedCompositeFieldContainer[StallSummary]
    window_seconds: int
    unavailable: str
    compaction_unavailable: str
    degraded: str
    def __init__(self, summaries: _Optional[_Iterable[_Union[StallSummary, _Mapping]]] = ..., window_seconds: _Optional[int] = ..., unavailable: _Optional[str] = ..., compaction_unavailable: _Optional[str] = ..., degraded: _Optional[str] = ...) -> None: ...

class StallSummary(_message.Message):
    __slots__ = ("container_id", "kind", "count", "total_ns", "buckets")
    CONTAINER_ID_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    COUNT_FIELD_NUMBER: _ClassVar[int]
    TOTAL_NS_FIELD_NUMBER: _ClassVar[int]
    BUCKETS_FIELD_NUMBER: _ClassVar[int]
    container_id: str
    kind: str
    count: int
    total_ns: int
    buckets: _containers.RepeatedScalarFieldContainer[int]
    def __init__(self, container_id: _Optional[str] = ..., kind: _Optional[str] = ..., count: _Optional[int] = ..., total_ns: _Optional[int] = ..., buckets: _Optional[_Iterable[int]] = ...) -> None: ...

class HelperEvents(_message.Message):
    __slots__ = ("events", "next_cursor", "epoch", "gap")
    EVENTS_FIELD_NUMBER: _ClassVar[int]
    NEXT_CURSOR_FIELD_NUMBER: _ClassVar[int]
    EPOCH_FIELD_NUMBER: _ClassVar[int]
    GAP_FIELD_NUMBER: _ClassVar[int]
    events: _containers.RepeatedCompositeFieldContainer[HostEvent]
    next_cursor: int
    epoch: int
    gap: bool
    def __init__(self, events: _Optional[_Iterable[_Union[HostEvent, _Mapping]]] = ..., next_cursor: _Optional[int] = ..., epoch: _Optional[int] = ..., gap: _Optional[bool] = ...) -> None: ...

class WriteKernelKnobs(_message.Message):
    __slots__ = ("drop_caches", "compact_memory")
    DROP_CACHES_FIELD_NUMBER: _ClassVar[int]
    COMPACT_MEMORY_FIELD_NUMBER: _ClassVar[int]
    drop_caches: int
    compact_memory: bool
    def __init__(self, drop_caches: _Optional[int] = ..., compact_memory: _Optional[bool] = ...) -> None: ...

class KnobsWritten(_message.Message):
    __slots__ = ("drop_caches_written", "compact_memory_written")
    DROP_CACHES_WRITTEN_FIELD_NUMBER: _ClassVar[int]
    COMPACT_MEMORY_WRITTEN_FIELD_NUMBER: _ClassVar[int]
    drop_caches_written: bool
    compact_memory_written: bool
    def __init__(self, drop_caches_written: _Optional[bool] = ..., compact_memory_written: _Optional[bool] = ...) -> None: ...

class ChownEngineCaches(_message.Message):
    __slots__ = ("dirs",)
    DIRS_FIELD_NUMBER: _ClassVar[int]
    dirs: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, dirs: _Optional[_Iterable[str]] = ...) -> None: ...

class CachesChowned(_message.Message):
    __slots__ = ("chowned", "missing", "entries_changed", "refused", "skipped", "skipped_total")
    CHOWNED_FIELD_NUMBER: _ClassVar[int]
    MISSING_FIELD_NUMBER: _ClassVar[int]
    ENTRIES_CHANGED_FIELD_NUMBER: _ClassVar[int]
    REFUSED_FIELD_NUMBER: _ClassVar[int]
    SKIPPED_FIELD_NUMBER: _ClassVar[int]
    SKIPPED_TOTAL_FIELD_NUMBER: _ClassVar[int]
    chowned: _containers.RepeatedScalarFieldContainer[str]
    missing: _containers.RepeatedScalarFieldContainer[str]
    entries_changed: int
    refused: _containers.RepeatedCompositeFieldContainer[CacheRefusal]
    skipped: _containers.RepeatedCompositeFieldContainer[CacheRefusal]
    skipped_total: int
    def __init__(self, chowned: _Optional[_Iterable[str]] = ..., missing: _Optional[_Iterable[str]] = ..., entries_changed: _Optional[int] = ..., refused: _Optional[_Iterable[_Union[CacheRefusal, _Mapping]]] = ..., skipped: _Optional[_Iterable[_Union[CacheRefusal, _Mapping]]] = ..., skipped_total: _Optional[int] = ...) -> None: ...

class CacheRefusal(_message.Message):
    __slots__ = ("dir", "reason", "partial")
    DIR_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    PARTIAL_FIELD_NUMBER: _ClassVar[int]
    dir: str
    reason: str
    partial: bool
    def __init__(self, dir: _Optional[str] = ..., reason: _Optional[str] = ..., partial: _Optional[bool] = ...) -> None: ...

class EnableLinger(_message.Message):
    __slots__ = ("user",)
    USER_FIELD_NUMBER: _ClassVar[int]
    user: str
    def __init__(self, user: _Optional[str] = ...) -> None: ...

class LingerEnabled(_message.Message):
    __slots__ = ("changed",)
    CHANGED_FIELD_NUMBER: _ClassVar[int]
    changed: bool
    def __init__(self, changed: _Optional[bool] = ...) -> None: ...

class AddAgentUserToGroup(_message.Message):
    __slots__ = ("group",)
    GROUP_FIELD_NUMBER: _ClassVar[int]
    group: str
    def __init__(self, group: _Optional[str] = ...) -> None: ...

class GroupAdded(_message.Message):
    __slots__ = ("changed",)
    CHANGED_FIELD_NUMBER: _ClassVar[int]
    changed: bool
    def __init__(self, changed: _Optional[bool] = ...) -> None: ...

class RestartDocker(_message.Message):
    __slots__ = ("force",)
    FORCE_FIELD_NUMBER: _ClassVar[int]
    force: bool
    def __init__(self, force: _Optional[bool] = ...) -> None: ...

class DockerRestarted(_message.Message):
    __slots__ = ("managed_running", "managed_running_known")
    MANAGED_RUNNING_FIELD_NUMBER: _ClassVar[int]
    MANAGED_RUNNING_KNOWN_FIELD_NUMBER: _ClassVar[int]
    managed_running: int
    managed_running_known: bool
    def __init__(self, managed_running: _Optional[int] = ..., managed_running_known: _Optional[bool] = ...) -> None: ...

class RestartUserManager(_message.Message):
    __slots__ = ("uid",)
    UID_FIELD_NUMBER: _ClassVar[int]
    uid: int
    def __init__(self, uid: _Optional[int] = ...) -> None: ...

class UserManagerRestarting(_message.Message):
    __slots__ = ("unit",)
    UNIT_FIELD_NUMBER: _ClassVar[int]
    unit: str
    def __init__(self, unit: _Optional[str] = ...) -> None: ...

class MoveAsideBuildkitDb(_message.Message):
    __slots__ = ("force",)
    FORCE_FIELD_NUMBER: _ClassVar[int]
    force: bool
    def __init__(self, force: _Optional[bool] = ...) -> None: ...

class BuildkitMoved(_message.Message):
    __slots__ = ("moved_to", "managed_running", "managed_running_known", "restart_failed", "restart_error")
    MOVED_TO_FIELD_NUMBER: _ClassVar[int]
    MANAGED_RUNNING_FIELD_NUMBER: _ClassVar[int]
    MANAGED_RUNNING_KNOWN_FIELD_NUMBER: _ClassVar[int]
    RESTART_FAILED_FIELD_NUMBER: _ClassVar[int]
    RESTART_ERROR_FIELD_NUMBER: _ClassVar[int]
    moved_to: str
    managed_running: int
    managed_running_known: bool
    restart_failed: bool
    restart_error: str
    def __init__(self, moved_to: _Optional[str] = ..., managed_running: _Optional[int] = ..., managed_running_known: _Optional[bool] = ..., restart_failed: _Optional[bool] = ..., restart_error: _Optional[str] = ...) -> None: ...

class SetTuning(_message.Message):
    __slots__ = ("id", "direction")
    ID_FIELD_NUMBER: _ClassVar[int]
    DIRECTION_FIELD_NUMBER: _ClassVar[int]
    id: str
    direction: str
    def __init__(self, id: _Optional[str] = ..., direction: _Optional[str] = ...) -> None: ...

class SetConsequentialTuning(_message.Message):
    __slots__ = ("id", "direction")
    ID_FIELD_NUMBER: _ClassVar[int]
    DIRECTION_FIELD_NUMBER: _ClassVar[int]
    id: str
    direction: str
    def __init__(self, id: _Optional[str] = ..., direction: _Optional[str] = ...) -> None: ...

class TuningSet(_message.Message):
    __slots__ = ("id", "direction", "steps_run", "steps_skipped")
    ID_FIELD_NUMBER: _ClassVar[int]
    DIRECTION_FIELD_NUMBER: _ClassVar[int]
    STEPS_RUN_FIELD_NUMBER: _ClassVar[int]
    STEPS_SKIPPED_FIELD_NUMBER: _ClassVar[int]
    id: str
    direction: str
    steps_run: int
    steps_skipped: int
    def __init__(self, id: _Optional[str] = ..., direction: _Optional[str] = ..., steps_run: _Optional[int] = ..., steps_skipped: _Optional[int] = ...) -> None: ...

class SetGpuPersistence(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class GpuPersistenceSet(_message.Message):
    __slots__ = ("method", "observed", "flag_run", "manager_unanswered")
    METHOD_FIELD_NUMBER: _ClassVar[int]
    OBSERVED_FIELD_NUMBER: _ClassVar[int]
    FLAG_RUN_FIELD_NUMBER: _ClassVar[int]
    MANAGER_UNANSWERED_FIELD_NUMBER: _ClassVar[int]
    method: str
    observed: str
    flag_run: bool
    manager_unanswered: bool
    def __init__(self, method: _Optional[str] = ..., observed: _Optional[str] = ..., flag_run: _Optional[bool] = ..., manager_unanswered: _Optional[bool] = ...) -> None: ...

class SetGpuClockLimit(_message.Message):
    __slots__ = ("max_mhz",)
    MAX_MHZ_FIELD_NUMBER: _ClassVar[int]
    max_mhz: int
    def __init__(self, max_mhz: _Optional[int] = ...) -> None: ...

class GpuClockLimitSet(_message.Message):
    __slots__ = ("limit_mhz", "max_mhz", "persisted", "active")
    LIMIT_MHZ_FIELD_NUMBER: _ClassVar[int]
    MAX_MHZ_FIELD_NUMBER: _ClassVar[int]
    PERSISTED_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_FIELD_NUMBER: _ClassVar[int]
    limit_mhz: int
    max_mhz: int
    persisted: bool
    active: bool
    def __init__(self, limit_mhz: _Optional[int] = ..., max_mhz: _Optional[int] = ..., persisted: _Optional[bool] = ..., active: _Optional[bool] = ...) -> None: ...

class GetGpuClockLimit(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class GpuClockLimitRead(_message.Message):
    __slots__ = ("limit_mhz", "max_mhz", "persisted", "active")
    LIMIT_MHZ_FIELD_NUMBER: _ClassVar[int]
    MAX_MHZ_FIELD_NUMBER: _ClassVar[int]
    PERSISTED_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_FIELD_NUMBER: _ClassVar[int]
    limit_mhz: int
    max_mhz: int
    persisted: bool
    active: bool
    def __init__(self, limit_mhz: _Optional[int] = ..., max_mhz: _Optional[int] = ..., persisted: _Optional[bool] = ..., active: _Optional[bool] = ...) -> None: ...

class SetTimeSync(_message.Message):
    __slots__ = ("enabled",)
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    enabled: bool
    def __init__(self, enabled: _Optional[bool] = ...) -> None: ...

class TimeSyncSet(_message.Message):
    __slots__ = ("enabled",)
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    enabled: bool
    def __init__(self, enabled: _Optional[bool] = ...) -> None: ...

class SetKernelCmdlineSnippet(_message.Message):
    __slots__ = ("id", "enabled")
    ID_FIELD_NUMBER: _ClassVar[int]
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    id: KernelSnippetId
    enabled: bool
    def __init__(self, id: _Optional[_Union[KernelSnippetId, str]] = ..., enabled: _Optional[bool] = ...) -> None: ...

class KernelCmdlineSnippetSet(_message.Message):
    __slots__ = ("id", "enabled", "changed", "path")
    ID_FIELD_NUMBER: _ClassVar[int]
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    CHANGED_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    id: KernelSnippetId
    enabled: bool
    changed: bool
    path: str
    def __init__(self, id: _Optional[_Union[KernelSnippetId, str]] = ..., enabled: _Optional[bool] = ..., changed: _Optional[bool] = ..., path: _Optional[str] = ...) -> None: ...

class SetGpuWiredLimit(_message.Message):
    __slots__ = ("limit_mb",)
    LIMIT_MB_FIELD_NUMBER: _ClassVar[int]
    limit_mb: int
    def __init__(self, limit_mb: _Optional[int] = ...) -> None: ...

class GpuWiredLimitSet(_message.Message):
    __slots__ = ("limit_mb",)
    LIMIT_MB_FIELD_NUMBER: _ClassVar[int]
    limit_mb: int
    def __init__(self, limit_mb: _Optional[int] = ...) -> None: ...

class SamplePowermetrics(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class PowermetricsSample(_message.Message):
    __slots__ = ("gpu_mhz", "gpu_max_mhz")
    GPU_MHZ_FIELD_NUMBER: _ClassVar[int]
    GPU_MAX_MHZ_FIELD_NUMBER: _ClassVar[int]
    gpu_mhz: int
    gpu_max_mhz: int
    def __init__(self, gpu_mhz: _Optional[int] = ..., gpu_max_mhz: _Optional[int] = ...) -> None: ...

class PurgeCaches(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class CachesPurged(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class SetServingPower(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class ServingPowerSet(_message.Message):
    __slots__ = ("sleep_minutes", "previous_sleep_minutes")
    SLEEP_MINUTES_FIELD_NUMBER: _ClassVar[int]
    PREVIOUS_SLEEP_MINUTES_FIELD_NUMBER: _ClassVar[int]
    sleep_minutes: int
    previous_sleep_minutes: int
    def __init__(self, sleep_minutes: _Optional[int] = ..., previous_sleep_minutes: _Optional[int] = ...) -> None: ...

class ConfigureFabricPort(_message.Message):
    __slots__ = ("netdev", "cidr", "mtu", "validate_only")
    NETDEV_FIELD_NUMBER: _ClassVar[int]
    CIDR_FIELD_NUMBER: _ClassVar[int]
    MTU_FIELD_NUMBER: _ClassVar[int]
    VALIDATE_ONLY_FIELD_NUMBER: _ClassVar[int]
    netdev: str
    cidr: str
    mtu: int
    validate_only: bool
    def __init__(self, netdev: _Optional[str] = ..., cidr: _Optional[str] = ..., mtu: _Optional[int] = ..., validate_only: _Optional[bool] = ...) -> None: ...

class FabricPortConfigured(_message.Message):
    __slots__ = ("connection_name", "steps")
    CONNECTION_NAME_FIELD_NUMBER: _ClassVar[int]
    STEPS_FIELD_NUMBER: _ClassVar[int]
    connection_name: str
    steps: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, connection_name: _Optional[str] = ..., steps: _Optional[_Iterable[str]] = ...) -> None: ...

class UpdateHelper(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class HelperUpdated(_message.Message):
    __slots__ = ("version", "serial", "min_serial", "restarting")
    VERSION_FIELD_NUMBER: _ClassVar[int]
    SERIAL_FIELD_NUMBER: _ClassVar[int]
    MIN_SERIAL_FIELD_NUMBER: _ClassVar[int]
    RESTARTING_FIELD_NUMBER: _ClassVar[int]
    version: str
    serial: int
    min_serial: int
    restarting: bool
    def __init__(self, version: _Optional[str] = ..., serial: _Optional[int] = ..., min_serial: _Optional[int] = ..., restarting: _Optional[bool] = ...) -> None: ...

class SensorRequest(_message.Message):
    __slots__ = ("sample", "events")
    SAMPLE_FIELD_NUMBER: _ClassVar[int]
    EVENTS_FIELD_NUMBER: _ClassVar[int]
    sample: SampleGpus
    events: ReadGpuEvents
    def __init__(self, sample: _Optional[_Union[SampleGpus, _Mapping]] = ..., events: _Optional[_Union[ReadGpuEvents, _Mapping]] = ...) -> None: ...

class SampleGpus(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class SensorReply(_message.Message):
    __slots__ = ("failure", "sample", "events")
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    SAMPLE_FIELD_NUMBER: _ClassVar[int]
    EVENTS_FIELD_NUMBER: _ClassVar[int]
    failure: Failure
    sample: GpuSample
    events: GpuEvents
    def __init__(self, failure: _Optional[_Union[Failure, _Mapping]] = ..., sample: _Optional[_Union[GpuSample, _Mapping]] = ..., events: _Optional[_Union[GpuEvents, _Mapping]] = ...) -> None: ...

class ReadGpuEvents(_message.Message):
    __slots__ = ("since", "max")
    SINCE_FIELD_NUMBER: _ClassVar[int]
    MAX_FIELD_NUMBER: _ClassVar[int]
    since: int
    max: int
    def __init__(self, since: _Optional[int] = ..., max: _Optional[int] = ...) -> None: ...

class GpuEvents(_message.Message):
    __slots__ = ("events", "next_cursor", "epoch", "gap", "registrations", "unavailable", "starting")
    EVENTS_FIELD_NUMBER: _ClassVar[int]
    NEXT_CURSOR_FIELD_NUMBER: _ClassVar[int]
    EPOCH_FIELD_NUMBER: _ClassVar[int]
    GAP_FIELD_NUMBER: _ClassVar[int]
    REGISTRATIONS_FIELD_NUMBER: _ClassVar[int]
    UNAVAILABLE_FIELD_NUMBER: _ClassVar[int]
    STARTING_FIELD_NUMBER: _ClassVar[int]
    events: _containers.RepeatedCompositeFieldContainer[HostEvent]
    next_cursor: int
    epoch: int
    gap: bool
    registrations: _containers.RepeatedCompositeFieldContainer[GpuEventRegistration]
    unavailable: str
    starting: bool
    def __init__(self, events: _Optional[_Iterable[_Union[HostEvent, _Mapping]]] = ..., next_cursor: _Optional[int] = ..., epoch: _Optional[int] = ..., gap: _Optional[bool] = ..., registrations: _Optional[_Iterable[_Union[GpuEventRegistration, _Mapping]]] = ..., unavailable: _Optional[str] = ..., starting: _Optional[bool] = ...) -> None: ...

class GpuEventRegistration(_message.Message):
    __slots__ = ("gpu_index", "type", "registered", "detail")
    GPU_INDEX_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    REGISTERED_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    gpu_index: int
    type: str
    registered: bool
    detail: str
    def __init__(self, gpu_index: _Optional[int] = ..., type: _Optional[str] = ..., registered: _Optional[bool] = ..., detail: _Optional[str] = ...) -> None: ...

class GpuSample(_message.Message):
    __slots__ = ("driver_version", "gpus", "processes", "problems", "cuda_driver_version")
    DRIVER_VERSION_FIELD_NUMBER: _ClassVar[int]
    GPUS_FIELD_NUMBER: _ClassVar[int]
    PROCESSES_FIELD_NUMBER: _ClassVar[int]
    PROBLEMS_FIELD_NUMBER: _ClassVar[int]
    CUDA_DRIVER_VERSION_FIELD_NUMBER: _ClassVar[int]
    driver_version: str
    gpus: _containers.RepeatedCompositeFieldContainer[SensorGpu]
    processes: _containers.RepeatedCompositeFieldContainer[SensorProcess]
    problems: _containers.RepeatedScalarFieldContainer[str]
    cuda_driver_version: str
    def __init__(self, driver_version: _Optional[str] = ..., gpus: _Optional[_Iterable[_Union[SensorGpu, _Mapping]]] = ..., processes: _Optional[_Iterable[_Union[SensorProcess, _Mapping]]] = ..., problems: _Optional[_Iterable[str]] = ..., cuda_driver_version: _Optional[str] = ...) -> None: ...

class SensorGpu(_message.Message):
    __slots__ = ("index", "name", "uuid", "memory_total_bytes", "memory_used_bytes", "memory_free_bytes", "utilization_percent", "temperature_celsius", "power_watts", "power_limit_watts", "graphics_clock_mhz", "graphics_clock_max_mhz", "sm_clock_mhz", "sm_clock_max_mhz", "video_clock_mhz", "video_clock_max_mhz", "mem_clock_mhz", "mem_clock_max_mhz", "performance_state", "throttle_reasons", "ecc_corrected", "ecc_uncorrected", "energy_millijoules", "pcie_gen", "pcie_width")
    INDEX_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    UUID_FIELD_NUMBER: _ClassVar[int]
    MEMORY_TOTAL_BYTES_FIELD_NUMBER: _ClassVar[int]
    MEMORY_USED_BYTES_FIELD_NUMBER: _ClassVar[int]
    MEMORY_FREE_BYTES_FIELD_NUMBER: _ClassVar[int]
    UTILIZATION_PERCENT_FIELD_NUMBER: _ClassVar[int]
    TEMPERATURE_CELSIUS_FIELD_NUMBER: _ClassVar[int]
    POWER_WATTS_FIELD_NUMBER: _ClassVar[int]
    POWER_LIMIT_WATTS_FIELD_NUMBER: _ClassVar[int]
    GRAPHICS_CLOCK_MHZ_FIELD_NUMBER: _ClassVar[int]
    GRAPHICS_CLOCK_MAX_MHZ_FIELD_NUMBER: _ClassVar[int]
    SM_CLOCK_MHZ_FIELD_NUMBER: _ClassVar[int]
    SM_CLOCK_MAX_MHZ_FIELD_NUMBER: _ClassVar[int]
    VIDEO_CLOCK_MHZ_FIELD_NUMBER: _ClassVar[int]
    VIDEO_CLOCK_MAX_MHZ_FIELD_NUMBER: _ClassVar[int]
    MEM_CLOCK_MHZ_FIELD_NUMBER: _ClassVar[int]
    MEM_CLOCK_MAX_MHZ_FIELD_NUMBER: _ClassVar[int]
    PERFORMANCE_STATE_FIELD_NUMBER: _ClassVar[int]
    THROTTLE_REASONS_FIELD_NUMBER: _ClassVar[int]
    ECC_CORRECTED_FIELD_NUMBER: _ClassVar[int]
    ECC_UNCORRECTED_FIELD_NUMBER: _ClassVar[int]
    ENERGY_MILLIJOULES_FIELD_NUMBER: _ClassVar[int]
    PCIE_GEN_FIELD_NUMBER: _ClassVar[int]
    PCIE_WIDTH_FIELD_NUMBER: _ClassVar[int]
    index: int
    name: str
    uuid: str
    memory_total_bytes: int
    memory_used_bytes: int
    memory_free_bytes: int
    utilization_percent: float
    temperature_celsius: float
    power_watts: float
    power_limit_watts: float
    graphics_clock_mhz: int
    graphics_clock_max_mhz: int
    sm_clock_mhz: int
    sm_clock_max_mhz: int
    video_clock_mhz: int
    video_clock_max_mhz: int
    mem_clock_mhz: int
    mem_clock_max_mhz: int
    performance_state: str
    throttle_reasons: ThrottleReasons
    ecc_corrected: int
    ecc_uncorrected: int
    energy_millijoules: int
    pcie_gen: int
    pcie_width: int
    def __init__(self, index: _Optional[int] = ..., name: _Optional[str] = ..., uuid: _Optional[str] = ..., memory_total_bytes: _Optional[int] = ..., memory_used_bytes: _Optional[int] = ..., memory_free_bytes: _Optional[int] = ..., utilization_percent: _Optional[float] = ..., temperature_celsius: _Optional[float] = ..., power_watts: _Optional[float] = ..., power_limit_watts: _Optional[float] = ..., graphics_clock_mhz: _Optional[int] = ..., graphics_clock_max_mhz: _Optional[int] = ..., sm_clock_mhz: _Optional[int] = ..., sm_clock_max_mhz: _Optional[int] = ..., video_clock_mhz: _Optional[int] = ..., video_clock_max_mhz: _Optional[int] = ..., mem_clock_mhz: _Optional[int] = ..., mem_clock_max_mhz: _Optional[int] = ..., performance_state: _Optional[str] = ..., throttle_reasons: _Optional[_Union[ThrottleReasons, _Mapping]] = ..., ecc_corrected: _Optional[int] = ..., ecc_uncorrected: _Optional[int] = ..., energy_millijoules: _Optional[int] = ..., pcie_gen: _Optional[int] = ..., pcie_width: _Optional[int] = ...) -> None: ...

class ThrottleReasons(_message.Message):
    __slots__ = ("active",)
    ACTIVE_FIELD_NUMBER: _ClassVar[int]
    active: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, active: _Optional[_Iterable[str]] = ...) -> None: ...

class SensorProcess(_message.Message):
    __slots__ = ("pid", "name", "used_memory_bytes", "gpu_index")
    PID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    USED_MEMORY_BYTES_FIELD_NUMBER: _ClassVar[int]
    GPU_INDEX_FIELD_NUMBER: _ClassVar[int]
    pid: int
    name: str
    used_memory_bytes: int
    gpu_index: int
    def __init__(self, pid: _Optional[int] = ..., name: _Optional[str] = ..., used_memory_bytes: _Optional[int] = ..., gpu_index: _Optional[int] = ...) -> None: ...
