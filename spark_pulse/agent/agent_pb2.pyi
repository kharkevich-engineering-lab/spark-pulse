from spark_pulse.agent import helper_pb2 as _helper_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class TrustBundleRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class TrustBundle(_message.Message):
    __slots__ = ("trust_bundle_pem",)
    TRUST_BUNDLE_PEM_FIELD_NUMBER: _ClassVar[int]
    trust_bundle_pem: bytes
    def __init__(self, trust_bundle_pem: _Optional[bytes] = ...) -> None: ...

class EnrollRequest(_message.Message):
    __slots__ = ("token", "csr_pem", "requested_name", "facts")
    TOKEN_FIELD_NUMBER: _ClassVar[int]
    CSR_PEM_FIELD_NUMBER: _ClassVar[int]
    REQUESTED_NAME_FIELD_NUMBER: _ClassVar[int]
    FACTS_FIELD_NUMBER: _ClassVar[int]
    token: str
    csr_pem: bytes
    requested_name: str
    facts: NodeFacts
    def __init__(self, token: _Optional[str] = ..., csr_pem: _Optional[bytes] = ..., requested_name: _Optional[str] = ..., facts: _Optional[_Union[NodeFacts, _Mapping]] = ...) -> None: ...

class RenewRequest(_message.Message):
    __slots__ = ("csr_pem", "facts")
    CSR_PEM_FIELD_NUMBER: _ClassVar[int]
    FACTS_FIELD_NUMBER: _ClassVar[int]
    csr_pem: bytes
    facts: NodeFacts
    def __init__(self, csr_pem: _Optional[bytes] = ..., facts: _Optional[_Union[NodeFacts, _Mapping]] = ...) -> None: ...

class Identity(_message.Message):
    __slots__ = ("node_id", "certificate_pem", "trust_bundle_pem", "trust_bundle_spki", "not_before_unix", "not_after_unix", "cluster_id", "epoch", "spiffe_id")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    CERTIFICATE_PEM_FIELD_NUMBER: _ClassVar[int]
    TRUST_BUNDLE_PEM_FIELD_NUMBER: _ClassVar[int]
    TRUST_BUNDLE_SPKI_FIELD_NUMBER: _ClassVar[int]
    NOT_BEFORE_UNIX_FIELD_NUMBER: _ClassVar[int]
    NOT_AFTER_UNIX_FIELD_NUMBER: _ClassVar[int]
    CLUSTER_ID_FIELD_NUMBER: _ClassVar[int]
    EPOCH_FIELD_NUMBER: _ClassVar[int]
    SPIFFE_ID_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    certificate_pem: bytes
    trust_bundle_pem: bytes
    trust_bundle_spki: str
    not_before_unix: int
    not_after_unix: int
    cluster_id: str
    epoch: int
    spiffe_id: str
    def __init__(self, node_id: _Optional[str] = ..., certificate_pem: _Optional[bytes] = ..., trust_bundle_pem: _Optional[bytes] = ..., trust_bundle_spki: _Optional[str] = ..., not_before_unix: _Optional[int] = ..., not_after_unix: _Optional[int] = ..., cluster_id: _Optional[str] = ..., epoch: _Optional[int] = ..., spiffe_id: _Optional[str] = ...) -> None: ...

class AgentMessage(_message.Message):
    __slots__ = ("hello", "heartbeat", "result", "progress")
    HELLO_FIELD_NUMBER: _ClassVar[int]
    HEARTBEAT_FIELD_NUMBER: _ClassVar[int]
    RESULT_FIELD_NUMBER: _ClassVar[int]
    PROGRESS_FIELD_NUMBER: _ClassVar[int]
    hello: Hello
    heartbeat: Heartbeat
    result: CommandResult
    progress: Progress
    def __init__(self, hello: _Optional[_Union[Hello, _Mapping]] = ..., heartbeat: _Optional[_Union[Heartbeat, _Mapping]] = ..., result: _Optional[_Union[CommandResult, _Mapping]] = ..., progress: _Optional[_Union[Progress, _Mapping]] = ...) -> None: ...

class ControlMessage(_message.Message):
    __slots__ = ("welcome", "command", "cancel", "not_leader")
    WELCOME_FIELD_NUMBER: _ClassVar[int]
    COMMAND_FIELD_NUMBER: _ClassVar[int]
    CANCEL_FIELD_NUMBER: _ClassVar[int]
    NOT_LEADER_FIELD_NUMBER: _ClassVar[int]
    welcome: Welcome
    command: Command
    cancel: Cancel
    not_leader: NotLeader
    def __init__(self, welcome: _Optional[_Union[Welcome, _Mapping]] = ..., command: _Optional[_Union[Command, _Mapping]] = ..., cancel: _Optional[_Union[Cancel, _Mapping]] = ..., not_leader: _Optional[_Union[NotLeader, _Mapping]] = ...) -> None: ...

class NotLeader(_message.Message):
    __slots__ = ("leader", "endpoints", "term")
    LEADER_FIELD_NUMBER: _ClassVar[int]
    ENDPOINTS_FIELD_NUMBER: _ClassVar[int]
    TERM_FIELD_NUMBER: _ClassVar[int]
    leader: str
    endpoints: _containers.RepeatedScalarFieldContainer[str]
    term: int
    def __init__(self, leader: _Optional[str] = ..., endpoints: _Optional[_Iterable[str]] = ..., term: _Optional[int] = ...) -> None: ...

class Hello(_message.Message):
    __slots__ = ("node_id", "agent_version", "facts", "known_epoch", "probe")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    AGENT_VERSION_FIELD_NUMBER: _ClassVar[int]
    FACTS_FIELD_NUMBER: _ClassVar[int]
    KNOWN_EPOCH_FIELD_NUMBER: _ClassVar[int]
    PROBE_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    agent_version: str
    facts: NodeFacts
    known_epoch: int
    probe: bool
    def __init__(self, node_id: _Optional[str] = ..., agent_version: _Optional[str] = ..., facts: _Optional[_Union[NodeFacts, _Mapping]] = ..., known_epoch: _Optional[int] = ..., probe: _Optional[bool] = ...) -> None: ...

class Welcome(_message.Message):
    __slots__ = ("cluster_id", "epoch", "server_time_unix", "probe_outbound", "hf_endpoints", "probe_registries", "endpoints")
    CLUSTER_ID_FIELD_NUMBER: _ClassVar[int]
    EPOCH_FIELD_NUMBER: _ClassVar[int]
    SERVER_TIME_UNIX_FIELD_NUMBER: _ClassVar[int]
    PROBE_OUTBOUND_FIELD_NUMBER: _ClassVar[int]
    HF_ENDPOINTS_FIELD_NUMBER: _ClassVar[int]
    PROBE_REGISTRIES_FIELD_NUMBER: _ClassVar[int]
    ENDPOINTS_FIELD_NUMBER: _ClassVar[int]
    cluster_id: str
    epoch: int
    server_time_unix: int
    probe_outbound: bool
    hf_endpoints: _containers.RepeatedScalarFieldContainer[str]
    probe_registries: _containers.RepeatedScalarFieldContainer[str]
    endpoints: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, cluster_id: _Optional[str] = ..., epoch: _Optional[int] = ..., server_time_unix: _Optional[int] = ..., probe_outbound: _Optional[bool] = ..., hf_endpoints: _Optional[_Iterable[str]] = ..., probe_registries: _Optional[_Iterable[str]] = ..., endpoints: _Optional[_Iterable[str]] = ...) -> None: ...

class Heartbeat(_message.Message):
    __slots__ = ("seq", "sent_unix", "facts")
    SEQ_FIELD_NUMBER: _ClassVar[int]
    SENT_UNIX_FIELD_NUMBER: _ClassVar[int]
    FACTS_FIELD_NUMBER: _ClassVar[int]
    seq: int
    sent_unix: int
    facts: NodeFacts
    def __init__(self, seq: _Optional[int] = ..., sent_unix: _Optional[int] = ..., facts: _Optional[_Union[NodeFacts, _Mapping]] = ...) -> None: ...

class Cancel(_message.Message):
    __slots__ = ("command_id", "epoch")
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    EPOCH_FIELD_NUMBER: _ClassVar[int]
    command_id: str
    epoch: int
    def __init__(self, command_id: _Optional[str] = ..., epoch: _Optional[int] = ...) -> None: ...

class Progress(_message.Message):
    __slots__ = ("command_id", "pull", "snapshot")
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    PULL_FIELD_NUMBER: _ClassVar[int]
    SNAPSHOT_FIELD_NUMBER: _ClassVar[int]
    command_id: str
    pull: PullProgress
    snapshot: SnapshotProgress
    def __init__(self, command_id: _Optional[str] = ..., pull: _Optional[_Union[PullProgress, _Mapping]] = ..., snapshot: _Optional[_Union[SnapshotProgress, _Mapping]] = ...) -> None: ...

class SnapshotProgress(_message.Message):
    __slots__ = ("current_file", "files_done", "files_total", "bytes_done", "bytes_total")
    CURRENT_FILE_FIELD_NUMBER: _ClassVar[int]
    FILES_DONE_FIELD_NUMBER: _ClassVar[int]
    FILES_TOTAL_FIELD_NUMBER: _ClassVar[int]
    BYTES_DONE_FIELD_NUMBER: _ClassVar[int]
    BYTES_TOTAL_FIELD_NUMBER: _ClassVar[int]
    current_file: str
    files_done: int
    files_total: int
    bytes_done: int
    bytes_total: int
    def __init__(self, current_file: _Optional[str] = ..., files_done: _Optional[int] = ..., files_total: _Optional[int] = ..., bytes_done: _Optional[int] = ..., bytes_total: _Optional[int] = ...) -> None: ...

class PullProgress(_message.Message):
    __slots__ = ("ref", "status", "layers", "bytes_done", "bytes_total", "percent")
    REF_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    LAYERS_FIELD_NUMBER: _ClassVar[int]
    BYTES_DONE_FIELD_NUMBER: _ClassVar[int]
    BYTES_TOTAL_FIELD_NUMBER: _ClassVar[int]
    PERCENT_FIELD_NUMBER: _ClassVar[int]
    ref: str
    status: str
    layers: int
    bytes_done: int
    bytes_total: int
    percent: float
    def __init__(self, ref: _Optional[str] = ..., status: _Optional[str] = ..., layers: _Optional[int] = ..., bytes_done: _Optional[int] = ..., bytes_total: _Optional[int] = ..., percent: _Optional[float] = ...) -> None: ...

class Command(_message.Message):
    __slots__ = ("command_id", "epoch", "timeout_seconds", "run_container", "ensure_directories", "stop_container", "get_container_status", "exec_in_container", "copy_to_container", "copy_dir_to_container", "get_logs", "list_managed_containers", "get_container_by_deployment", "get_container_by_recipe", "image_exists", "image_info", "list_images", "pull_image", "remove_image", "get_facts", "get_node_stats", "list_snapshot", "remove_snapshot", "terminate_process", "configure_fabric", "install_bundle", "scan_cache", "clean_cache", "compact_memory", "probe_outbound", "invoke_helper", "get_helper_status", "get_host_events", "probe_serve_process", "check_node", "diagnose", "download_snapshot", "serve_snapshot", "stop_serve", "prune_snapshot", "run_native", "stop_native", "get_native_status", "get_native_logs", "list_native", "fetch_artifact", "get_artifact", "set_memory_guard")
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    EPOCH_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_SECONDS_FIELD_NUMBER: _ClassVar[int]
    RUN_CONTAINER_FIELD_NUMBER: _ClassVar[int]
    ENSURE_DIRECTORIES_FIELD_NUMBER: _ClassVar[int]
    STOP_CONTAINER_FIELD_NUMBER: _ClassVar[int]
    GET_CONTAINER_STATUS_FIELD_NUMBER: _ClassVar[int]
    EXEC_IN_CONTAINER_FIELD_NUMBER: _ClassVar[int]
    COPY_TO_CONTAINER_FIELD_NUMBER: _ClassVar[int]
    COPY_DIR_TO_CONTAINER_FIELD_NUMBER: _ClassVar[int]
    GET_LOGS_FIELD_NUMBER: _ClassVar[int]
    LIST_MANAGED_CONTAINERS_FIELD_NUMBER: _ClassVar[int]
    GET_CONTAINER_BY_DEPLOYMENT_FIELD_NUMBER: _ClassVar[int]
    GET_CONTAINER_BY_RECIPE_FIELD_NUMBER: _ClassVar[int]
    IMAGE_EXISTS_FIELD_NUMBER: _ClassVar[int]
    IMAGE_INFO_FIELD_NUMBER: _ClassVar[int]
    LIST_IMAGES_FIELD_NUMBER: _ClassVar[int]
    PULL_IMAGE_FIELD_NUMBER: _ClassVar[int]
    REMOVE_IMAGE_FIELD_NUMBER: _ClassVar[int]
    GET_FACTS_FIELD_NUMBER: _ClassVar[int]
    GET_NODE_STATS_FIELD_NUMBER: _ClassVar[int]
    LIST_SNAPSHOT_FIELD_NUMBER: _ClassVar[int]
    REMOVE_SNAPSHOT_FIELD_NUMBER: _ClassVar[int]
    TERMINATE_PROCESS_FIELD_NUMBER: _ClassVar[int]
    CONFIGURE_FABRIC_FIELD_NUMBER: _ClassVar[int]
    INSTALL_BUNDLE_FIELD_NUMBER: _ClassVar[int]
    SCAN_CACHE_FIELD_NUMBER: _ClassVar[int]
    CLEAN_CACHE_FIELD_NUMBER: _ClassVar[int]
    COMPACT_MEMORY_FIELD_NUMBER: _ClassVar[int]
    PROBE_OUTBOUND_FIELD_NUMBER: _ClassVar[int]
    INVOKE_HELPER_FIELD_NUMBER: _ClassVar[int]
    GET_HELPER_STATUS_FIELD_NUMBER: _ClassVar[int]
    GET_HOST_EVENTS_FIELD_NUMBER: _ClassVar[int]
    PROBE_SERVE_PROCESS_FIELD_NUMBER: _ClassVar[int]
    CHECK_NODE_FIELD_NUMBER: _ClassVar[int]
    DIAGNOSE_FIELD_NUMBER: _ClassVar[int]
    DOWNLOAD_SNAPSHOT_FIELD_NUMBER: _ClassVar[int]
    SERVE_SNAPSHOT_FIELD_NUMBER: _ClassVar[int]
    STOP_SERVE_FIELD_NUMBER: _ClassVar[int]
    PRUNE_SNAPSHOT_FIELD_NUMBER: _ClassVar[int]
    RUN_NATIVE_FIELD_NUMBER: _ClassVar[int]
    STOP_NATIVE_FIELD_NUMBER: _ClassVar[int]
    GET_NATIVE_STATUS_FIELD_NUMBER: _ClassVar[int]
    GET_NATIVE_LOGS_FIELD_NUMBER: _ClassVar[int]
    LIST_NATIVE_FIELD_NUMBER: _ClassVar[int]
    FETCH_ARTIFACT_FIELD_NUMBER: _ClassVar[int]
    GET_ARTIFACT_FIELD_NUMBER: _ClassVar[int]
    SET_MEMORY_GUARD_FIELD_NUMBER: _ClassVar[int]
    command_id: str
    epoch: int
    timeout_seconds: float
    run_container: RunContainer
    ensure_directories: EnsureDirectories
    stop_container: StopContainer
    get_container_status: GetContainerStatus
    exec_in_container: ExecInContainer
    copy_to_container: CopyToContainer
    copy_dir_to_container: CopyDirToContainer
    get_logs: GetLogs
    list_managed_containers: ListManagedContainers
    get_container_by_deployment: GetContainerByDeployment
    get_container_by_recipe: GetContainerByRecipe
    image_exists: ImageExists
    image_info: ImageInfo
    list_images: ListImages
    pull_image: PullImage
    remove_image: RemoveImage
    get_facts: GetFacts
    get_node_stats: GetNodeStats
    list_snapshot: ListSnapshot
    remove_snapshot: RemoveSnapshot
    terminate_process: TerminateProcess
    configure_fabric: ConfigureFabric
    install_bundle: InstallBundle
    scan_cache: ScanCache
    clean_cache: CleanCache
    compact_memory: CompactMemory
    probe_outbound: ProbeOutbound
    invoke_helper: InvokeHelper
    get_helper_status: GetHelperStatus
    get_host_events: GetHostEvents
    probe_serve_process: ProbeServeProcess
    check_node: CheckNode
    diagnose: Diagnose
    download_snapshot: DownloadSnapshot
    serve_snapshot: ServeSnapshot
    stop_serve: StopServe
    prune_snapshot: PruneSnapshot
    run_native: RunNative
    stop_native: StopNative
    get_native_status: GetNativeStatus
    get_native_logs: GetNativeLogs
    list_native: ListNative
    fetch_artifact: FetchArtifact
    get_artifact: GetArtifact
    set_memory_guard: SetMemoryGuard
    def __init__(self, command_id: _Optional[str] = ..., epoch: _Optional[int] = ..., timeout_seconds: _Optional[float] = ..., run_container: _Optional[_Union[RunContainer, _Mapping]] = ..., ensure_directories: _Optional[_Union[EnsureDirectories, _Mapping]] = ..., stop_container: _Optional[_Union[StopContainer, _Mapping]] = ..., get_container_status: _Optional[_Union[GetContainerStatus, _Mapping]] = ..., exec_in_container: _Optional[_Union[ExecInContainer, _Mapping]] = ..., copy_to_container: _Optional[_Union[CopyToContainer, _Mapping]] = ..., copy_dir_to_container: _Optional[_Union[CopyDirToContainer, _Mapping]] = ..., get_logs: _Optional[_Union[GetLogs, _Mapping]] = ..., list_managed_containers: _Optional[_Union[ListManagedContainers, _Mapping]] = ..., get_container_by_deployment: _Optional[_Union[GetContainerByDeployment, _Mapping]] = ..., get_container_by_recipe: _Optional[_Union[GetContainerByRecipe, _Mapping]] = ..., image_exists: _Optional[_Union[ImageExists, _Mapping]] = ..., image_info: _Optional[_Union[ImageInfo, _Mapping]] = ..., list_images: _Optional[_Union[ListImages, _Mapping]] = ..., pull_image: _Optional[_Union[PullImage, _Mapping]] = ..., remove_image: _Optional[_Union[RemoveImage, _Mapping]] = ..., get_facts: _Optional[_Union[GetFacts, _Mapping]] = ..., get_node_stats: _Optional[_Union[GetNodeStats, _Mapping]] = ..., list_snapshot: _Optional[_Union[ListSnapshot, _Mapping]] = ..., remove_snapshot: _Optional[_Union[RemoveSnapshot, _Mapping]] = ..., terminate_process: _Optional[_Union[TerminateProcess, _Mapping]] = ..., configure_fabric: _Optional[_Union[ConfigureFabric, _Mapping]] = ..., install_bundle: _Optional[_Union[InstallBundle, _Mapping]] = ..., scan_cache: _Optional[_Union[ScanCache, _Mapping]] = ..., clean_cache: _Optional[_Union[CleanCache, _Mapping]] = ..., compact_memory: _Optional[_Union[CompactMemory, _Mapping]] = ..., probe_outbound: _Optional[_Union[ProbeOutbound, _Mapping]] = ..., invoke_helper: _Optional[_Union[InvokeHelper, _Mapping]] = ..., get_helper_status: _Optional[_Union[GetHelperStatus, _Mapping]] = ..., get_host_events: _Optional[_Union[GetHostEvents, _Mapping]] = ..., probe_serve_process: _Optional[_Union[ProbeServeProcess, _Mapping]] = ..., check_node: _Optional[_Union[CheckNode, _Mapping]] = ..., diagnose: _Optional[_Union[Diagnose, _Mapping]] = ..., download_snapshot: _Optional[_Union[DownloadSnapshot, _Mapping]] = ..., serve_snapshot: _Optional[_Union[ServeSnapshot, _Mapping]] = ..., stop_serve: _Optional[_Union[StopServe, _Mapping]] = ..., prune_snapshot: _Optional[_Union[PruneSnapshot, _Mapping]] = ..., run_native: _Optional[_Union[RunNative, _Mapping]] = ..., stop_native: _Optional[_Union[StopNative, _Mapping]] = ..., get_native_status: _Optional[_Union[GetNativeStatus, _Mapping]] = ..., get_native_logs: _Optional[_Union[GetNativeLogs, _Mapping]] = ..., list_native: _Optional[_Union[ListNative, _Mapping]] = ..., fetch_artifact: _Optional[_Union[FetchArtifact, _Mapping]] = ..., get_artifact: _Optional[_Union[GetArtifact, _Mapping]] = ..., set_memory_guard: _Optional[_Union[SetMemoryGuard, _Mapping]] = ...) -> None: ...

class CommandResult(_message.Message):
    __slots__ = ("command_id", "failure", "container", "strings", "boolean", "status", "exec", "text", "containers", "image", "images", "pull", "facts", "stats", "snapshot", "removal", "termination", "fabric", "bundle_installed", "cache_scan", "cache_clean", "memory_compaction", "outbound", "helper_answer", "helper_status", "host_events", "serve_probe", "node_checks", "diagnosis", "snapshot_transfer", "snapshot_served", "snapshot_pruning", "artifact", "memory_guard")
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    CONTAINER_FIELD_NUMBER: _ClassVar[int]
    STRINGS_FIELD_NUMBER: _ClassVar[int]
    BOOLEAN_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    EXEC_FIELD_NUMBER: _ClassVar[int]
    TEXT_FIELD_NUMBER: _ClassVar[int]
    CONTAINERS_FIELD_NUMBER: _ClassVar[int]
    IMAGE_FIELD_NUMBER: _ClassVar[int]
    IMAGES_FIELD_NUMBER: _ClassVar[int]
    PULL_FIELD_NUMBER: _ClassVar[int]
    FACTS_FIELD_NUMBER: _ClassVar[int]
    STATS_FIELD_NUMBER: _ClassVar[int]
    SNAPSHOT_FIELD_NUMBER: _ClassVar[int]
    REMOVAL_FIELD_NUMBER: _ClassVar[int]
    TERMINATION_FIELD_NUMBER: _ClassVar[int]
    FABRIC_FIELD_NUMBER: _ClassVar[int]
    BUNDLE_INSTALLED_FIELD_NUMBER: _ClassVar[int]
    CACHE_SCAN_FIELD_NUMBER: _ClassVar[int]
    CACHE_CLEAN_FIELD_NUMBER: _ClassVar[int]
    MEMORY_COMPACTION_FIELD_NUMBER: _ClassVar[int]
    OUTBOUND_FIELD_NUMBER: _ClassVar[int]
    HELPER_ANSWER_FIELD_NUMBER: _ClassVar[int]
    HELPER_STATUS_FIELD_NUMBER: _ClassVar[int]
    HOST_EVENTS_FIELD_NUMBER: _ClassVar[int]
    SERVE_PROBE_FIELD_NUMBER: _ClassVar[int]
    NODE_CHECKS_FIELD_NUMBER: _ClassVar[int]
    DIAGNOSIS_FIELD_NUMBER: _ClassVar[int]
    SNAPSHOT_TRANSFER_FIELD_NUMBER: _ClassVar[int]
    SNAPSHOT_SERVED_FIELD_NUMBER: _ClassVar[int]
    SNAPSHOT_PRUNING_FIELD_NUMBER: _ClassVar[int]
    ARTIFACT_FIELD_NUMBER: _ClassVar[int]
    MEMORY_GUARD_FIELD_NUMBER: _ClassVar[int]
    command_id: str
    failure: CommandFailure
    container: ContainerRef
    strings: StringList
    boolean: BoolValue
    status: ContainerStatus
    exec: ExecOutcome
    text: StringValue
    containers: ContainerList
    image: ImageRef
    images: ImageList
    pull: PullOutcome
    facts: NodeFacts
    stats: NodeStats
    snapshot: SnapshotListing
    removal: SnapshotRemoval
    termination: ProcessTermination
    fabric: FabricResult
    bundle_installed: BundleInstalled
    cache_scan: CacheScan
    cache_clean: CacheClean
    memory_compaction: MemoryCompaction
    outbound: OutboundReach
    helper_answer: HelperAnswer
    helper_status: HelperStatus
    host_events: HostEvents
    serve_probe: ServeProcessProbe
    node_checks: NodeChecks
    diagnosis: Diagnosis
    snapshot_transfer: SnapshotTransfer
    snapshot_served: SnapshotServed
    snapshot_pruning: SnapshotPruning
    artifact: ArtifactRef
    memory_guard: MemoryGuard
    def __init__(self, command_id: _Optional[str] = ..., failure: _Optional[_Union[CommandFailure, _Mapping]] = ..., container: _Optional[_Union[ContainerRef, _Mapping]] = ..., strings: _Optional[_Union[StringList, _Mapping]] = ..., boolean: _Optional[_Union[BoolValue, _Mapping]] = ..., status: _Optional[_Union[ContainerStatus, _Mapping]] = ..., exec: _Optional[_Union[ExecOutcome, _Mapping]] = ..., text: _Optional[_Union[StringValue, _Mapping]] = ..., containers: _Optional[_Union[ContainerList, _Mapping]] = ..., image: _Optional[_Union[ImageRef, _Mapping]] = ..., images: _Optional[_Union[ImageList, _Mapping]] = ..., pull: _Optional[_Union[PullOutcome, _Mapping]] = ..., facts: _Optional[_Union[NodeFacts, _Mapping]] = ..., stats: _Optional[_Union[NodeStats, _Mapping]] = ..., snapshot: _Optional[_Union[SnapshotListing, _Mapping]] = ..., removal: _Optional[_Union[SnapshotRemoval, _Mapping]] = ..., termination: _Optional[_Union[ProcessTermination, _Mapping]] = ..., fabric: _Optional[_Union[FabricResult, _Mapping]] = ..., bundle_installed: _Optional[_Union[BundleInstalled, _Mapping]] = ..., cache_scan: _Optional[_Union[CacheScan, _Mapping]] = ..., cache_clean: _Optional[_Union[CacheClean, _Mapping]] = ..., memory_compaction: _Optional[_Union[MemoryCompaction, _Mapping]] = ..., outbound: _Optional[_Union[OutboundReach, _Mapping]] = ..., helper_answer: _Optional[_Union[HelperAnswer, _Mapping]] = ..., helper_status: _Optional[_Union[HelperStatus, _Mapping]] = ..., host_events: _Optional[_Union[HostEvents, _Mapping]] = ..., serve_probe: _Optional[_Union[ServeProcessProbe, _Mapping]] = ..., node_checks: _Optional[_Union[NodeChecks, _Mapping]] = ..., diagnosis: _Optional[_Union[Diagnosis, _Mapping]] = ..., snapshot_transfer: _Optional[_Union[SnapshotTransfer, _Mapping]] = ..., snapshot_served: _Optional[_Union[SnapshotServed, _Mapping]] = ..., snapshot_pruning: _Optional[_Union[SnapshotPruning, _Mapping]] = ..., artifact: _Optional[_Union[ArtifactRef, _Mapping]] = ..., memory_guard: _Optional[_Union[MemoryGuard, _Mapping]] = ...) -> None: ...

class CommandFailure(_message.Message):
    __slots__ = ("type", "message")
    TYPE_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    type: str
    message: str
    def __init__(self, type: _Optional[str] = ..., message: _Optional[str] = ...) -> None: ...

class RunContainer(_message.Message):
    __slots__ = ("image", "name", "env_vars", "metadata", "privileged", "memory_limit_gb", "shm_size_gb", "pids_limit", "nofile_limit", "cache_dirs", "port_mappings", "entrypoint_clear", "detach", "command", "mounts", "network_host", "ipc_host", "devices", "cap_add", "ulimits", "auto_remove", "user")
    class EnvVarsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    class MountsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    class UlimitsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    IMAGE_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    ENV_VARS_FIELD_NUMBER: _ClassVar[int]
    METADATA_FIELD_NUMBER: _ClassVar[int]
    PRIVILEGED_FIELD_NUMBER: _ClassVar[int]
    MEMORY_LIMIT_GB_FIELD_NUMBER: _ClassVar[int]
    SHM_SIZE_GB_FIELD_NUMBER: _ClassVar[int]
    PIDS_LIMIT_FIELD_NUMBER: _ClassVar[int]
    NOFILE_LIMIT_FIELD_NUMBER: _ClassVar[int]
    CACHE_DIRS_FIELD_NUMBER: _ClassVar[int]
    PORT_MAPPINGS_FIELD_NUMBER: _ClassVar[int]
    ENTRYPOINT_CLEAR_FIELD_NUMBER: _ClassVar[int]
    DETACH_FIELD_NUMBER: _ClassVar[int]
    COMMAND_FIELD_NUMBER: _ClassVar[int]
    MOUNTS_FIELD_NUMBER: _ClassVar[int]
    NETWORK_HOST_FIELD_NUMBER: _ClassVar[int]
    IPC_HOST_FIELD_NUMBER: _ClassVar[int]
    DEVICES_FIELD_NUMBER: _ClassVar[int]
    CAP_ADD_FIELD_NUMBER: _ClassVar[int]
    ULIMITS_FIELD_NUMBER: _ClassVar[int]
    AUTO_REMOVE_FIELD_NUMBER: _ClassVar[int]
    USER_FIELD_NUMBER: _ClassVar[int]
    image: str
    name: str
    env_vars: _containers.ScalarMap[str, str]
    metadata: ContainerMetadata
    privileged: bool
    memory_limit_gb: float
    shm_size_gb: float
    pids_limit: int
    nofile_limit: int
    cache_dirs: _containers.RepeatedScalarFieldContainer[str]
    port_mappings: _containers.RepeatedScalarFieldContainer[str]
    entrypoint_clear: bool
    detach: bool
    command: Cmd
    mounts: _containers.ScalarMap[str, str]
    network_host: bool
    ipc_host: bool
    devices: _containers.RepeatedScalarFieldContainer[str]
    cap_add: _containers.RepeatedScalarFieldContainer[str]
    ulimits: _containers.ScalarMap[str, str]
    auto_remove: bool
    user: str
    def __init__(self, image: _Optional[str] = ..., name: _Optional[str] = ..., env_vars: _Optional[_Mapping[str, str]] = ..., metadata: _Optional[_Union[ContainerMetadata, _Mapping]] = ..., privileged: _Optional[bool] = ..., memory_limit_gb: _Optional[float] = ..., shm_size_gb: _Optional[float] = ..., pids_limit: _Optional[int] = ..., nofile_limit: _Optional[int] = ..., cache_dirs: _Optional[_Iterable[str]] = ..., port_mappings: _Optional[_Iterable[str]] = ..., entrypoint_clear: _Optional[bool] = ..., detach: _Optional[bool] = ..., command: _Optional[_Union[Cmd, _Mapping]] = ..., mounts: _Optional[_Mapping[str, str]] = ..., network_host: _Optional[bool] = ..., ipc_host: _Optional[bool] = ..., devices: _Optional[_Iterable[str]] = ..., cap_add: _Optional[_Iterable[str]] = ..., ulimits: _Optional[_Mapping[str, str]] = ..., auto_remove: _Optional[bool] = ..., user: _Optional[str] = ...) -> None: ...

class RunNative(_message.Message):
    __slots__ = ("name", "argv", "env_vars", "metadata")
    class EnvVarsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    NAME_FIELD_NUMBER: _ClassVar[int]
    ARGV_FIELD_NUMBER: _ClassVar[int]
    ENV_VARS_FIELD_NUMBER: _ClassVar[int]
    METADATA_FIELD_NUMBER: _ClassVar[int]
    name: str
    argv: _containers.RepeatedScalarFieldContainer[str]
    env_vars: _containers.ScalarMap[str, str]
    metadata: ContainerMetadata
    def __init__(self, name: _Optional[str] = ..., argv: _Optional[_Iterable[str]] = ..., env_vars: _Optional[_Mapping[str, str]] = ..., metadata: _Optional[_Union[ContainerMetadata, _Mapping]] = ...) -> None: ...

class StopNative(_message.Message):
    __slots__ = ("name",)
    NAME_FIELD_NUMBER: _ClassVar[int]
    name: str
    def __init__(self, name: _Optional[str] = ...) -> None: ...

class GetNativeStatus(_message.Message):
    __slots__ = ("name",)
    NAME_FIELD_NUMBER: _ClassVar[int]
    name: str
    def __init__(self, name: _Optional[str] = ...) -> None: ...

class GetNativeLogs(_message.Message):
    __slots__ = ("name", "tail")
    NAME_FIELD_NUMBER: _ClassVar[int]
    TAIL_FIELD_NUMBER: _ClassVar[int]
    name: str
    tail: int
    def __init__(self, name: _Optional[str] = ..., tail: _Optional[int] = ...) -> None: ...

class ListNative(_message.Message):
    __slots__ = ("labels",)
    class LabelsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    LABELS_FIELD_NUMBER: _ClassVar[int]
    labels: _containers.ScalarMap[str, str]
    def __init__(self, labels: _Optional[_Mapping[str, str]] = ...) -> None: ...

class FetchArtifact(_message.Message):
    __slots__ = ("name", "url", "sha256", "size_bytes", "entry", "want_progress")
    NAME_FIELD_NUMBER: _ClassVar[int]
    URL_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    SIZE_BYTES_FIELD_NUMBER: _ClassVar[int]
    ENTRY_FIELD_NUMBER: _ClassVar[int]
    WANT_PROGRESS_FIELD_NUMBER: _ClassVar[int]
    name: str
    url: str
    sha256: str
    size_bytes: int
    entry: str
    want_progress: bool
    def __init__(self, name: _Optional[str] = ..., url: _Optional[str] = ..., sha256: _Optional[str] = ..., size_bytes: _Optional[int] = ..., entry: _Optional[str] = ..., want_progress: _Optional[bool] = ...) -> None: ...

class GetArtifact(_message.Message):
    __slots__ = ("name", "sha256", "entry")
    NAME_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    ENTRY_FIELD_NUMBER: _ClassVar[int]
    name: str
    sha256: str
    entry: str
    def __init__(self, name: _Optional[str] = ..., sha256: _Optional[str] = ..., entry: _Optional[str] = ...) -> None: ...

class ArtifactRef(_message.Message):
    __slots__ = ("present", "path", "reason")
    PRESENT_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    present: bool
    path: str
    reason: str
    def __init__(self, present: _Optional[bool] = ..., path: _Optional[str] = ..., reason: _Optional[str] = ...) -> None: ...

class EnsureDirectories(_message.Message):
    __slots__ = ("paths",)
    PATHS_FIELD_NUMBER: _ClassVar[int]
    paths: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, paths: _Optional[_Iterable[str]] = ...) -> None: ...

class StopContainer(_message.Message):
    __slots__ = ("name", "timeout")
    NAME_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_FIELD_NUMBER: _ClassVar[int]
    name: str
    timeout: int
    def __init__(self, name: _Optional[str] = ..., timeout: _Optional[int] = ...) -> None: ...

class GetContainerStatus(_message.Message):
    __slots__ = ("name",)
    NAME_FIELD_NUMBER: _ClassVar[int]
    name: str
    def __init__(self, name: _Optional[str] = ...) -> None: ...

class ExecInContainer(_message.Message):
    __slots__ = ("container", "command", "detach", "timeout", "user")
    CONTAINER_FIELD_NUMBER: _ClassVar[int]
    COMMAND_FIELD_NUMBER: _ClassVar[int]
    DETACH_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_FIELD_NUMBER: _ClassVar[int]
    USER_FIELD_NUMBER: _ClassVar[int]
    container: str
    command: Cmd
    detach: bool
    timeout: int
    user: str
    def __init__(self, container: _Optional[str] = ..., command: _Optional[_Union[Cmd, _Mapping]] = ..., detach: _Optional[bool] = ..., timeout: _Optional[int] = ..., user: _Optional[str] = ...) -> None: ...

class CopyToContainer(_message.Message):
    __slots__ = ("container", "remote_path", "content", "mode", "timeout", "source_name")
    CONTAINER_FIELD_NUMBER: _ClassVar[int]
    REMOTE_PATH_FIELD_NUMBER: _ClassVar[int]
    CONTENT_FIELD_NUMBER: _ClassVar[int]
    MODE_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_FIELD_NUMBER: _ClassVar[int]
    SOURCE_NAME_FIELD_NUMBER: _ClassVar[int]
    container: str
    remote_path: str
    content: bytes
    mode: int
    timeout: int
    source_name: str
    def __init__(self, container: _Optional[str] = ..., remote_path: _Optional[str] = ..., content: _Optional[bytes] = ..., mode: _Optional[int] = ..., timeout: _Optional[int] = ..., source_name: _Optional[str] = ...) -> None: ...

class CopyDirToContainer(_message.Message):
    __slots__ = ("container", "remote_path", "tar_gz", "timeout", "source_name")
    CONTAINER_FIELD_NUMBER: _ClassVar[int]
    REMOTE_PATH_FIELD_NUMBER: _ClassVar[int]
    TAR_GZ_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_FIELD_NUMBER: _ClassVar[int]
    SOURCE_NAME_FIELD_NUMBER: _ClassVar[int]
    container: str
    remote_path: str
    tar_gz: bytes
    timeout: int
    source_name: str
    def __init__(self, container: _Optional[str] = ..., remote_path: _Optional[str] = ..., tar_gz: _Optional[bytes] = ..., timeout: _Optional[int] = ..., source_name: _Optional[str] = ...) -> None: ...

class GetLogs(_message.Message):
    __slots__ = ("name", "tail")
    NAME_FIELD_NUMBER: _ClassVar[int]
    TAIL_FIELD_NUMBER: _ClassVar[int]
    name: str
    tail: int
    def __init__(self, name: _Optional[str] = ..., tail: _Optional[int] = ...) -> None: ...

class ListManagedContainers(_message.Message):
    __slots__ = ("labels",)
    class LabelsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    LABELS_FIELD_NUMBER: _ClassVar[int]
    labels: _containers.ScalarMap[str, str]
    def __init__(self, labels: _Optional[_Mapping[str, str]] = ...) -> None: ...

class GetContainerByDeployment(_message.Message):
    __slots__ = ("deployment",)
    DEPLOYMENT_FIELD_NUMBER: _ClassVar[int]
    deployment: str
    def __init__(self, deployment: _Optional[str] = ...) -> None: ...

class GetContainerByRecipe(_message.Message):
    __slots__ = ("recipe",)
    RECIPE_FIELD_NUMBER: _ClassVar[int]
    recipe: str
    def __init__(self, recipe: _Optional[str] = ...) -> None: ...

class ImageExists(_message.Message):
    __slots__ = ("ref",)
    REF_FIELD_NUMBER: _ClassVar[int]
    ref: str
    def __init__(self, ref: _Optional[str] = ...) -> None: ...

class ImageInfo(_message.Message):
    __slots__ = ("ref",)
    REF_FIELD_NUMBER: _ClassVar[int]
    ref: str
    def __init__(self, ref: _Optional[str] = ...) -> None: ...

class ListImages(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class PullImage(_message.Message):
    __slots__ = ("ref", "want_progress", "interval", "stall_timeout", "relay")
    REF_FIELD_NUMBER: _ClassVar[int]
    WANT_PROGRESS_FIELD_NUMBER: _ClassVar[int]
    INTERVAL_FIELD_NUMBER: _ClassVar[int]
    STALL_TIMEOUT_FIELD_NUMBER: _ClassVar[int]
    RELAY_FIELD_NUMBER: _ClassVar[int]
    ref: str
    want_progress: bool
    interval: float
    stall_timeout: float
    relay: str
    def __init__(self, ref: _Optional[str] = ..., want_progress: _Optional[bool] = ..., interval: _Optional[float] = ..., stall_timeout: _Optional[float] = ..., relay: _Optional[str] = ...) -> None: ...

class RemoveImage(_message.Message):
    __slots__ = ("ref", "force")
    REF_FIELD_NUMBER: _ClassVar[int]
    FORCE_FIELD_NUMBER: _ClassVar[int]
    ref: str
    force: bool
    def __init__(self, ref: _Optional[str] = ..., force: _Optional[bool] = ...) -> None: ...

class GetFacts(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class GetNodeStats(_message.Message):
    __slots__ = ("include", "stall_event_ms")
    INCLUDE_FIELD_NUMBER: _ClassVar[int]
    STALL_EVENT_MS_FIELD_NUMBER: _ClassVar[int]
    include: _containers.RepeatedScalarFieldContainer[str]
    stall_event_ms: int
    def __init__(self, include: _Optional[_Iterable[str]] = ..., stall_event_ms: _Optional[int] = ...) -> None: ...

class ListSnapshot(_message.Message):
    __slots__ = ("repo_path", "revision", "deep")
    REPO_PATH_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    DEEP_FIELD_NUMBER: _ClassVar[int]
    repo_path: str
    revision: str
    deep: bool
    def __init__(self, repo_path: _Optional[str] = ..., revision: _Optional[str] = ..., deep: _Optional[bool] = ...) -> None: ...

class RemoveSnapshot(_message.Message):
    __slots__ = ("repo_path", "revision")
    REPO_PATH_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    repo_path: str
    revision: str
    def __init__(self, repo_path: _Optional[str] = ..., revision: _Optional[str] = ...) -> None: ...

class PruneSnapshot(_message.Message):
    __slots__ = ("repo_path", "revision", "keep_paths", "marker_json")
    REPO_PATH_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    KEEP_PATHS_FIELD_NUMBER: _ClassVar[int]
    MARKER_JSON_FIELD_NUMBER: _ClassVar[int]
    repo_path: str
    revision: str
    keep_paths: _containers.RepeatedScalarFieldContainer[str]
    marker_json: str
    def __init__(self, repo_path: _Optional[str] = ..., revision: _Optional[str] = ..., keep_paths: _Optional[_Iterable[str]] = ..., marker_json: _Optional[str] = ...) -> None: ...

class SnapshotPruning(_message.Message):
    __slots__ = ("files_removed", "blobs_removed", "freed_bytes", "files_kept", "resolved_path")
    FILES_REMOVED_FIELD_NUMBER: _ClassVar[int]
    BLOBS_REMOVED_FIELD_NUMBER: _ClassVar[int]
    FREED_BYTES_FIELD_NUMBER: _ClassVar[int]
    FILES_KEPT_FIELD_NUMBER: _ClassVar[int]
    RESOLVED_PATH_FIELD_NUMBER: _ClassVar[int]
    files_removed: int
    blobs_removed: int
    freed_bytes: int
    files_kept: int
    resolved_path: str
    def __init__(self, files_removed: _Optional[int] = ..., blobs_removed: _Optional[int] = ..., freed_bytes: _Optional[int] = ..., files_kept: _Optional[int] = ..., resolved_path: _Optional[str] = ...) -> None: ...

class SnapshotEntry(_message.Message):
    __slots__ = ("path", "size_bytes", "sha256", "git_sha1")
    PATH_FIELD_NUMBER: _ClassVar[int]
    SIZE_BYTES_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    GIT_SHA1_FIELD_NUMBER: _ClassVar[int]
    path: str
    size_bytes: int
    sha256: str
    git_sha1: str
    def __init__(self, path: _Optional[str] = ..., size_bytes: _Optional[int] = ..., sha256: _Optional[str] = ..., git_sha1: _Optional[str] = ...) -> None: ...

class DownloadSnapshot(_message.Message):
    __slots__ = ("repo_path", "model_id", "revision", "ref", "endpoint", "token", "files", "trees_json", "marker_json", "parallel_files", "want_progress", "peer", "force")
    REPO_PATH_FIELD_NUMBER: _ClassVar[int]
    MODEL_ID_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    REF_FIELD_NUMBER: _ClassVar[int]
    ENDPOINT_FIELD_NUMBER: _ClassVar[int]
    TOKEN_FIELD_NUMBER: _ClassVar[int]
    FILES_FIELD_NUMBER: _ClassVar[int]
    TREES_JSON_FIELD_NUMBER: _ClassVar[int]
    MARKER_JSON_FIELD_NUMBER: _ClassVar[int]
    PARALLEL_FILES_FIELD_NUMBER: _ClassVar[int]
    WANT_PROGRESS_FIELD_NUMBER: _ClassVar[int]
    PEER_FIELD_NUMBER: _ClassVar[int]
    FORCE_FIELD_NUMBER: _ClassVar[int]
    repo_path: str
    model_id: str
    revision: str
    ref: str
    endpoint: str
    token: str
    files: _containers.RepeatedCompositeFieldContainer[SnapshotEntry]
    trees_json: str
    marker_json: str
    parallel_files: int
    want_progress: bool
    peer: PeerSource
    force: bool
    def __init__(self, repo_path: _Optional[str] = ..., model_id: _Optional[str] = ..., revision: _Optional[str] = ..., ref: _Optional[str] = ..., endpoint: _Optional[str] = ..., token: _Optional[str] = ..., files: _Optional[_Iterable[_Union[SnapshotEntry, _Mapping]]] = ..., trees_json: _Optional[str] = ..., marker_json: _Optional[str] = ..., parallel_files: _Optional[int] = ..., want_progress: _Optional[bool] = ..., peer: _Optional[_Union[PeerSource, _Mapping]] = ..., force: _Optional[bool] = ...) -> None: ...

class PeerSource(_message.Message):
    __slots__ = ("source_node_id", "addresses", "port", "ticket")
    SOURCE_NODE_ID_FIELD_NUMBER: _ClassVar[int]
    ADDRESSES_FIELD_NUMBER: _ClassVar[int]
    PORT_FIELD_NUMBER: _ClassVar[int]
    TICKET_FIELD_NUMBER: _ClassVar[int]
    source_node_id: str
    addresses: _containers.RepeatedScalarFieldContainer[str]
    port: int
    ticket: str
    def __init__(self, source_node_id: _Optional[str] = ..., addresses: _Optional[_Iterable[str]] = ..., port: _Optional[int] = ..., ticket: _Optional[str] = ...) -> None: ...

class ServeSnapshot(_message.Message):
    __slots__ = ("repo_path", "revision", "bind_addresses", "ticket_verifier", "ttl_seconds")
    REPO_PATH_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    BIND_ADDRESSES_FIELD_NUMBER: _ClassVar[int]
    TICKET_VERIFIER_FIELD_NUMBER: _ClassVar[int]
    TTL_SECONDS_FIELD_NUMBER: _ClassVar[int]
    repo_path: str
    revision: str
    bind_addresses: _containers.RepeatedScalarFieldContainer[str]
    ticket_verifier: bytes
    ttl_seconds: int
    def __init__(self, repo_path: _Optional[str] = ..., revision: _Optional[str] = ..., bind_addresses: _Optional[_Iterable[str]] = ..., ticket_verifier: _Optional[bytes] = ..., ttl_seconds: _Optional[int] = ...) -> None: ...

class StopServe(_message.Message):
    __slots__ = ("serve_id",)
    SERVE_ID_FIELD_NUMBER: _ClassVar[int]
    serve_id: str
    def __init__(self, serve_id: _Optional[str] = ...) -> None: ...

class SnapshotTransfer(_message.Message):
    __slots__ = ("files_done", "bytes_done", "repo_path", "snapshot_path", "failed_paths", "address_used")
    FILES_DONE_FIELD_NUMBER: _ClassVar[int]
    BYTES_DONE_FIELD_NUMBER: _ClassVar[int]
    REPO_PATH_FIELD_NUMBER: _ClassVar[int]
    SNAPSHOT_PATH_FIELD_NUMBER: _ClassVar[int]
    FAILED_PATHS_FIELD_NUMBER: _ClassVar[int]
    ADDRESS_USED_FIELD_NUMBER: _ClassVar[int]
    files_done: int
    bytes_done: int
    repo_path: str
    snapshot_path: str
    failed_paths: _containers.RepeatedScalarFieldContainer[str]
    address_used: str
    def __init__(self, files_done: _Optional[int] = ..., bytes_done: _Optional[int] = ..., repo_path: _Optional[str] = ..., snapshot_path: _Optional[str] = ..., failed_paths: _Optional[_Iterable[str]] = ..., address_used: _Optional[str] = ...) -> None: ...

class SnapshotServed(_message.Message):
    __slots__ = ("serve_id", "port", "expires_unix", "addresses")
    SERVE_ID_FIELD_NUMBER: _ClassVar[int]
    PORT_FIELD_NUMBER: _ClassVar[int]
    EXPIRES_UNIX_FIELD_NUMBER: _ClassVar[int]
    ADDRESSES_FIELD_NUMBER: _ClassVar[int]
    serve_id: str
    port: int
    expires_unix: int
    addresses: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, serve_id: _Optional[str] = ..., port: _Optional[int] = ..., expires_unix: _Optional[int] = ..., addresses: _Optional[_Iterable[str]] = ...) -> None: ...

class Cmd(_message.Message):
    __slots__ = ("shell", "argv")
    SHELL_FIELD_NUMBER: _ClassVar[int]
    ARGV_FIELD_NUMBER: _ClassVar[int]
    shell: str
    argv: Argv
    def __init__(self, shell: _Optional[str] = ..., argv: _Optional[_Union[Argv, _Mapping]] = ...) -> None: ...

class Argv(_message.Message):
    __slots__ = ("parts",)
    PARTS_FIELD_NUMBER: _ClassVar[int]
    parts: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, parts: _Optional[_Iterable[str]] = ...) -> None: ...

class BoolValue(_message.Message):
    __slots__ = ("value",)
    VALUE_FIELD_NUMBER: _ClassVar[int]
    value: bool
    def __init__(self, value: _Optional[bool] = ...) -> None: ...

class StringValue(_message.Message):
    __slots__ = ("value",)
    VALUE_FIELD_NUMBER: _ClassVar[int]
    value: str
    def __init__(self, value: _Optional[str] = ...) -> None: ...

class StringList(_message.Message):
    __slots__ = ("values",)
    VALUES_FIELD_NUMBER: _ClassVar[int]
    values: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, values: _Optional[_Iterable[str]] = ...) -> None: ...

class ContainerMetadata(_message.Message):
    __slots__ = ("deployment", "recipe", "image", "mode", "created_at", "memory_limit_gb", "shm_size_gb", "privileged", "generation", "rank", "world_size")
    DEPLOYMENT_FIELD_NUMBER: _ClassVar[int]
    RECIPE_FIELD_NUMBER: _ClassVar[int]
    IMAGE_FIELD_NUMBER: _ClassVar[int]
    MODE_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_FIELD_NUMBER: _ClassVar[int]
    MEMORY_LIMIT_GB_FIELD_NUMBER: _ClassVar[int]
    SHM_SIZE_GB_FIELD_NUMBER: _ClassVar[int]
    PRIVILEGED_FIELD_NUMBER: _ClassVar[int]
    GENERATION_FIELD_NUMBER: _ClassVar[int]
    RANK_FIELD_NUMBER: _ClassVar[int]
    WORLD_SIZE_FIELD_NUMBER: _ClassVar[int]
    deployment: str
    recipe: str
    image: str
    mode: str
    created_at: str
    memory_limit_gb: float
    shm_size_gb: float
    privileged: bool
    generation: int
    rank: int
    world_size: int
    def __init__(self, deployment: _Optional[str] = ..., recipe: _Optional[str] = ..., image: _Optional[str] = ..., mode: _Optional[str] = ..., created_at: _Optional[str] = ..., memory_limit_gb: _Optional[float] = ..., shm_size_gb: _Optional[float] = ..., privileged: _Optional[bool] = ..., generation: _Optional[int] = ..., rank: _Optional[int] = ..., world_size: _Optional[int] = ...) -> None: ...

class ContainerInfo(_message.Message):
    __slots__ = ("id", "name", "status", "image", "metadata", "labels")
    class LabelsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    IMAGE_FIELD_NUMBER: _ClassVar[int]
    METADATA_FIELD_NUMBER: _ClassVar[int]
    LABELS_FIELD_NUMBER: _ClassVar[int]
    id: str
    name: str
    status: str
    image: str
    metadata: ContainerMetadata
    labels: _containers.ScalarMap[str, str]
    def __init__(self, id: _Optional[str] = ..., name: _Optional[str] = ..., status: _Optional[str] = ..., image: _Optional[str] = ..., metadata: _Optional[_Union[ContainerMetadata, _Mapping]] = ..., labels: _Optional[_Mapping[str, str]] = ...) -> None: ...

class ContainerRef(_message.Message):
    __slots__ = ("found", "container")
    FOUND_FIELD_NUMBER: _ClassVar[int]
    CONTAINER_FIELD_NUMBER: _ClassVar[int]
    found: bool
    container: ContainerInfo
    def __init__(self, found: _Optional[bool] = ..., container: _Optional[_Union[ContainerInfo, _Mapping]] = ...) -> None: ...

class ContainerList(_message.Message):
    __slots__ = ("containers",)
    CONTAINERS_FIELD_NUMBER: _ClassVar[int]
    containers: _containers.RepeatedCompositeFieldContainer[ContainerInfo]
    def __init__(self, containers: _Optional[_Iterable[_Union[ContainerInfo, _Mapping]]] = ...) -> None: ...

class ContainerStatus(_message.Message):
    __slots__ = ("status", "running", "id", "state_json", "error")
    STATUS_FIELD_NUMBER: _ClassVar[int]
    RUNNING_FIELD_NUMBER: _ClassVar[int]
    ID_FIELD_NUMBER: _ClassVar[int]
    STATE_JSON_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    status: str
    running: bool
    id: str
    state_json: str
    error: str
    def __init__(self, status: _Optional[str] = ..., running: _Optional[bool] = ..., id: _Optional[str] = ..., state_json: _Optional[str] = ..., error: _Optional[str] = ...) -> None: ...

class ExecOutcome(_message.Message):
    __slots__ = ("returncode", "stdout", "stderr")
    RETURNCODE_FIELD_NUMBER: _ClassVar[int]
    STDOUT_FIELD_NUMBER: _ClassVar[int]
    STDERR_FIELD_NUMBER: _ClassVar[int]
    returncode: int
    stdout: str
    stderr: str
    def __init__(self, returncode: _Optional[int] = ..., stdout: _Optional[str] = ..., stderr: _Optional[str] = ...) -> None: ...

class ImageInfoValue(_message.Message):
    __slots__ = ("id", "size_bytes", "created", "repo_tags", "repo_digests")
    ID_FIELD_NUMBER: _ClassVar[int]
    SIZE_BYTES_FIELD_NUMBER: _ClassVar[int]
    CREATED_FIELD_NUMBER: _ClassVar[int]
    REPO_TAGS_FIELD_NUMBER: _ClassVar[int]
    REPO_DIGESTS_FIELD_NUMBER: _ClassVar[int]
    id: str
    size_bytes: int
    created: str
    repo_tags: _containers.RepeatedScalarFieldContainer[str]
    repo_digests: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, id: _Optional[str] = ..., size_bytes: _Optional[int] = ..., created: _Optional[str] = ..., repo_tags: _Optional[_Iterable[str]] = ..., repo_digests: _Optional[_Iterable[str]] = ...) -> None: ...

class ImageRef(_message.Message):
    __slots__ = ("found", "image")
    FOUND_FIELD_NUMBER: _ClassVar[int]
    IMAGE_FIELD_NUMBER: _ClassVar[int]
    found: bool
    image: ImageInfoValue
    def __init__(self, found: _Optional[bool] = ..., image: _Optional[_Union[ImageInfoValue, _Mapping]] = ...) -> None: ...

class ImageList(_message.Message):
    __slots__ = ("images",)
    IMAGES_FIELD_NUMBER: _ClassVar[int]
    images: _containers.RepeatedCompositeFieldContainer[ImageInfoValue]
    def __init__(self, images: _Optional[_Iterable[_Union[ImageInfoValue, _Mapping]]] = ...) -> None: ...

class PullOutcome(_message.Message):
    __slots__ = ("ref", "repository", "tag", "bytes_done", "bytes_total", "percent", "id", "size_bytes")
    REF_FIELD_NUMBER: _ClassVar[int]
    REPOSITORY_FIELD_NUMBER: _ClassVar[int]
    TAG_FIELD_NUMBER: _ClassVar[int]
    BYTES_DONE_FIELD_NUMBER: _ClassVar[int]
    BYTES_TOTAL_FIELD_NUMBER: _ClassVar[int]
    PERCENT_FIELD_NUMBER: _ClassVar[int]
    ID_FIELD_NUMBER: _ClassVar[int]
    SIZE_BYTES_FIELD_NUMBER: _ClassVar[int]
    ref: str
    repository: str
    tag: str
    bytes_done: int
    bytes_total: int
    percent: float
    id: str
    size_bytes: int
    def __init__(self, ref: _Optional[str] = ..., repository: _Optional[str] = ..., tag: _Optional[str] = ..., bytes_done: _Optional[int] = ..., bytes_total: _Optional[int] = ..., percent: _Optional[float] = ..., id: _Optional[str] = ..., size_bytes: _Optional[int] = ...) -> None: ...

class GpuStat(_message.Message):
    __slots__ = ("index", "name", "uuid", "memory_total_bytes", "memory_used_bytes", "memory_free_bytes", "utilization_percent", "temperature_celsius", "power_watts", "power_limit_watts", "graphics_clock_mhz", "graphics_clock_max_mhz", "sm_clock_mhz", "sm_clock_max_mhz", "video_clock_mhz", "video_clock_max_mhz", "mem_clock_mhz", "mem_clock_max_mhz", "performance_state", "throttle_reasons", "ecc_corrected", "ecc_uncorrected", "energy_millijoules", "pcie_gen", "pcie_width", "driver_version", "cuda_driver_version", "working_set_bytes", "wired_limit_mb")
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
    DRIVER_VERSION_FIELD_NUMBER: _ClassVar[int]
    CUDA_DRIVER_VERSION_FIELD_NUMBER: _ClassVar[int]
    WORKING_SET_BYTES_FIELD_NUMBER: _ClassVar[int]
    WIRED_LIMIT_MB_FIELD_NUMBER: _ClassVar[int]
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
    throttle_reasons: _helper_pb2.ThrottleReasons
    ecc_corrected: int
    ecc_uncorrected: int
    energy_millijoules: int
    pcie_gen: int
    pcie_width: int
    driver_version: str
    cuda_driver_version: str
    working_set_bytes: int
    wired_limit_mb: int
    def __init__(self, index: _Optional[int] = ..., name: _Optional[str] = ..., uuid: _Optional[str] = ..., memory_total_bytes: _Optional[int] = ..., memory_used_bytes: _Optional[int] = ..., memory_free_bytes: _Optional[int] = ..., utilization_percent: _Optional[float] = ..., temperature_celsius: _Optional[float] = ..., power_watts: _Optional[float] = ..., power_limit_watts: _Optional[float] = ..., graphics_clock_mhz: _Optional[int] = ..., graphics_clock_max_mhz: _Optional[int] = ..., sm_clock_mhz: _Optional[int] = ..., sm_clock_max_mhz: _Optional[int] = ..., video_clock_mhz: _Optional[int] = ..., video_clock_max_mhz: _Optional[int] = ..., mem_clock_mhz: _Optional[int] = ..., mem_clock_max_mhz: _Optional[int] = ..., performance_state: _Optional[str] = ..., throttle_reasons: _Optional[_Union[_helper_pb2.ThrottleReasons, _Mapping]] = ..., ecc_corrected: _Optional[int] = ..., ecc_uncorrected: _Optional[int] = ..., energy_millijoules: _Optional[int] = ..., pcie_gen: _Optional[int] = ..., pcie_width: _Optional[int] = ..., driver_version: _Optional[str] = ..., cuda_driver_version: _Optional[str] = ..., working_set_bytes: _Optional[int] = ..., wired_limit_mb: _Optional[int] = ...) -> None: ...

class GpuProcess(_message.Message):
    __slots__ = ("pid", "name", "used_memory_bytes", "container_id", "gpu_percent")
    PID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    USED_MEMORY_BYTES_FIELD_NUMBER: _ClassVar[int]
    CONTAINER_ID_FIELD_NUMBER: _ClassVar[int]
    GPU_PERCENT_FIELD_NUMBER: _ClassVar[int]
    pid: int
    name: str
    used_memory_bytes: int
    container_id: str
    gpu_percent: float
    def __init__(self, pid: _Optional[int] = ..., name: _Optional[str] = ..., used_memory_bytes: _Optional[int] = ..., container_id: _Optional[str] = ..., gpu_percent: _Optional[float] = ...) -> None: ...

class MacPressure(_message.Message):
    __slots__ = ("level", "available_percent", "wired_bytes", "compressed_bytes", "swap_used_bytes")
    LEVEL_FIELD_NUMBER: _ClassVar[int]
    AVAILABLE_PERCENT_FIELD_NUMBER: _ClassVar[int]
    WIRED_BYTES_FIELD_NUMBER: _ClassVar[int]
    COMPRESSED_BYTES_FIELD_NUMBER: _ClassVar[int]
    SWAP_USED_BYTES_FIELD_NUMBER: _ClassVar[int]
    level: int
    available_percent: int
    wired_bytes: int
    compressed_bytes: int
    swap_used_bytes: int
    def __init__(self, level: _Optional[int] = ..., available_percent: _Optional[int] = ..., wired_bytes: _Optional[int] = ..., compressed_bytes: _Optional[int] = ..., swap_used_bytes: _Optional[int] = ...) -> None: ...

class MemoryStat(_message.Message):
    __slots__ = ("total_bytes", "used_bytes", "available_bytes")
    TOTAL_BYTES_FIELD_NUMBER: _ClassVar[int]
    USED_BYTES_FIELD_NUMBER: _ClassVar[int]
    AVAILABLE_BYTES_FIELD_NUMBER: _ClassVar[int]
    total_bytes: int
    used_bytes: int
    available_bytes: int
    def __init__(self, total_bytes: _Optional[int] = ..., used_bytes: _Optional[int] = ..., available_bytes: _Optional[int] = ...) -> None: ...

class DiskStat(_message.Message):
    __slots__ = ("mount", "total_bytes", "used_bytes", "free_bytes")
    MOUNT_FIELD_NUMBER: _ClassVar[int]
    TOTAL_BYTES_FIELD_NUMBER: _ClassVar[int]
    USED_BYTES_FIELD_NUMBER: _ClassVar[int]
    FREE_BYTES_FIELD_NUMBER: _ClassVar[int]
    mount: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    def __init__(self, mount: _Optional[str] = ..., total_bytes: _Optional[int] = ..., used_bytes: _Optional[int] = ..., free_bytes: _Optional[int] = ...) -> None: ...

class NodeStats(_message.Message):
    __slots__ = ("gpus", "memory", "disks", "processes", "cpu_count", "load_average_1m", "unavailable", "buddy", "pressure", "vm_counters", "hub", "stalls", "stalls_window_seconds", "gpu_source", "gpu_source_detail", "mac_pressure", "thermal_state", "fabric", "cpu_percent", "cpu_busiest_core_percent", "hottest_sensor_celsius", "hottest_sensor_name", "memory_guard")
    class VmCountersEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: int
        def __init__(self, key: _Optional[str] = ..., value: _Optional[int] = ...) -> None: ...
    GPUS_FIELD_NUMBER: _ClassVar[int]
    MEMORY_FIELD_NUMBER: _ClassVar[int]
    DISKS_FIELD_NUMBER: _ClassVar[int]
    PROCESSES_FIELD_NUMBER: _ClassVar[int]
    CPU_COUNT_FIELD_NUMBER: _ClassVar[int]
    LOAD_AVERAGE_1M_FIELD_NUMBER: _ClassVar[int]
    UNAVAILABLE_FIELD_NUMBER: _ClassVar[int]
    BUDDY_FIELD_NUMBER: _ClassVar[int]
    PRESSURE_FIELD_NUMBER: _ClassVar[int]
    VM_COUNTERS_FIELD_NUMBER: _ClassVar[int]
    HUB_FIELD_NUMBER: _ClassVar[int]
    STALLS_FIELD_NUMBER: _ClassVar[int]
    STALLS_WINDOW_SECONDS_FIELD_NUMBER: _ClassVar[int]
    GPU_SOURCE_FIELD_NUMBER: _ClassVar[int]
    GPU_SOURCE_DETAIL_FIELD_NUMBER: _ClassVar[int]
    MAC_PRESSURE_FIELD_NUMBER: _ClassVar[int]
    THERMAL_STATE_FIELD_NUMBER: _ClassVar[int]
    FABRIC_FIELD_NUMBER: _ClassVar[int]
    CPU_PERCENT_FIELD_NUMBER: _ClassVar[int]
    CPU_BUSIEST_CORE_PERCENT_FIELD_NUMBER: _ClassVar[int]
    HOTTEST_SENSOR_CELSIUS_FIELD_NUMBER: _ClassVar[int]
    HOTTEST_SENSOR_NAME_FIELD_NUMBER: _ClassVar[int]
    MEMORY_GUARD_FIELD_NUMBER: _ClassVar[int]
    gpus: _containers.RepeatedCompositeFieldContainer[GpuStat]
    memory: MemoryStat
    disks: _containers.RepeatedCompositeFieldContainer[DiskStat]
    processes: _containers.RepeatedCompositeFieldContainer[GpuProcess]
    cpu_count: int
    load_average_1m: float
    unavailable: _containers.RepeatedScalarFieldContainer[str]
    buddy: BuddyInfo
    pressure: PressureStat
    vm_counters: _containers.ScalarMap[str, int]
    hub: HubSpace
    stalls: _containers.RepeatedCompositeFieldContainer[StallSummary]
    stalls_window_seconds: int
    gpu_source: str
    gpu_source_detail: str
    mac_pressure: MacPressure
    thermal_state: int
    fabric: FabricStats
    cpu_percent: float
    cpu_busiest_core_percent: float
    hottest_sensor_celsius: float
    hottest_sensor_name: str
    memory_guard: MemoryGuard
    def __init__(self, gpus: _Optional[_Iterable[_Union[GpuStat, _Mapping]]] = ..., memory: _Optional[_Union[MemoryStat, _Mapping]] = ..., disks: _Optional[_Iterable[_Union[DiskStat, _Mapping]]] = ..., processes: _Optional[_Iterable[_Union[GpuProcess, _Mapping]]] = ..., cpu_count: _Optional[int] = ..., load_average_1m: _Optional[float] = ..., unavailable: _Optional[_Iterable[str]] = ..., buddy: _Optional[_Union[BuddyInfo, _Mapping]] = ..., pressure: _Optional[_Union[PressureStat, _Mapping]] = ..., vm_counters: _Optional[_Mapping[str, int]] = ..., hub: _Optional[_Union[HubSpace, _Mapping]] = ..., stalls: _Optional[_Iterable[_Union[StallSummary, _Mapping]]] = ..., stalls_window_seconds: _Optional[int] = ..., gpu_source: _Optional[str] = ..., gpu_source_detail: _Optional[str] = ..., mac_pressure: _Optional[_Union[MacPressure, _Mapping]] = ..., thermal_state: _Optional[int] = ..., fabric: _Optional[_Union[FabricStats, _Mapping]] = ..., cpu_percent: _Optional[float] = ..., cpu_busiest_core_percent: _Optional[float] = ..., hottest_sensor_celsius: _Optional[float] = ..., hottest_sensor_name: _Optional[str] = ..., memory_guard: _Optional[_Union[MemoryGuard, _Mapping]] = ...) -> None: ...

class SetMemoryGuard(_message.Message):
    __slots__ = ("mode", "loading_deployments", "loading_known")
    MODE_FIELD_NUMBER: _ClassVar[int]
    LOADING_DEPLOYMENTS_FIELD_NUMBER: _ClassVar[int]
    LOADING_KNOWN_FIELD_NUMBER: _ClassVar[int]
    mode: str
    loading_deployments: _containers.RepeatedScalarFieldContainer[str]
    loading_known: bool
    def __init__(self, mode: _Optional[str] = ..., loading_deployments: _Optional[_Iterable[str]] = ..., loading_known: _Optional[bool] = ...) -> None: ...

class MemoryGuard(_message.Message):
    __slots__ = ("mode", "state", "reason", "locked", "more_warns", "last_warn_unix_ms", "dropped_samples", "dropped_verdicts", "dropped_events")
    MODE_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    LOCKED_FIELD_NUMBER: _ClassVar[int]
    MORE_WARNS_FIELD_NUMBER: _ClassVar[int]
    LAST_WARN_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    DROPPED_SAMPLES_FIELD_NUMBER: _ClassVar[int]
    DROPPED_VERDICTS_FIELD_NUMBER: _ClassVar[int]
    DROPPED_EVENTS_FIELD_NUMBER: _ClassVar[int]
    mode: str
    state: str
    reason: str
    locked: bool
    more_warns: int
    last_warn_unix_ms: int
    dropped_samples: int
    dropped_verdicts: int
    dropped_events: int
    def __init__(self, mode: _Optional[str] = ..., state: _Optional[str] = ..., reason: _Optional[str] = ..., locked: _Optional[bool] = ..., more_warns: _Optional[int] = ..., last_warn_unix_ms: _Optional[int] = ..., dropped_samples: _Optional[int] = ..., dropped_verdicts: _Optional[int] = ..., dropped_events: _Optional[int] = ...) -> None: ...

class FabricStats(_message.Message):
    __slots__ = ("ports", "uptime_ms")
    PORTS_FIELD_NUMBER: _ClassVar[int]
    UPTIME_MS_FIELD_NUMBER: _ClassVar[int]
    ports: _containers.RepeatedCompositeFieldContainer[FabricPortStat]
    uptime_ms: int
    def __init__(self, ports: _Optional[_Iterable[_Union[FabricPortStat, _Mapping]]] = ..., uptime_ms: _Optional[int] = ...) -> None: ...

class FabricPortStat(_message.Message):
    __slots__ = ("hca", "netdev", "is_up", "speed_mbps", "rdma_tx_bytes", "rdma_rx_bytes", "net_tx_bytes", "net_rx_bytes")
    HCA_FIELD_NUMBER: _ClassVar[int]
    NETDEV_FIELD_NUMBER: _ClassVar[int]
    IS_UP_FIELD_NUMBER: _ClassVar[int]
    SPEED_MBPS_FIELD_NUMBER: _ClassVar[int]
    RDMA_TX_BYTES_FIELD_NUMBER: _ClassVar[int]
    RDMA_RX_BYTES_FIELD_NUMBER: _ClassVar[int]
    NET_TX_BYTES_FIELD_NUMBER: _ClassVar[int]
    NET_RX_BYTES_FIELD_NUMBER: _ClassVar[int]
    hca: str
    netdev: str
    is_up: bool
    speed_mbps: int
    rdma_tx_bytes: int
    rdma_rx_bytes: int
    net_tx_bytes: int
    net_rx_bytes: int
    def __init__(self, hca: _Optional[str] = ..., netdev: _Optional[str] = ..., is_up: _Optional[bool] = ..., speed_mbps: _Optional[int] = ..., rdma_tx_bytes: _Optional[int] = ..., rdma_rx_bytes: _Optional[int] = ..., net_tx_bytes: _Optional[int] = ..., net_rx_bytes: _Optional[int] = ...) -> None: ...

class HubSpace(_message.Message):
    __slots__ = ("path", "total_bytes", "free_bytes")
    PATH_FIELD_NUMBER: _ClassVar[int]
    TOTAL_BYTES_FIELD_NUMBER: _ClassVar[int]
    FREE_BYTES_FIELD_NUMBER: _ClassVar[int]
    path: str
    total_bytes: int
    free_bytes: int
    def __init__(self, path: _Optional[str] = ..., total_bytes: _Optional[int] = ..., free_bytes: _Optional[int] = ...) -> None: ...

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

class PressureStat(_message.Message):
    __slots__ = ("some", "full")
    SOME_FIELD_NUMBER: _ClassVar[int]
    FULL_FIELD_NUMBER: _ClassVar[int]
    some: PsiLine
    full: PsiLine
    def __init__(self, some: _Optional[_Union[PsiLine, _Mapping]] = ..., full: _Optional[_Union[PsiLine, _Mapping]] = ...) -> None: ...

class PsiLine(_message.Message):
    __slots__ = ("avg10", "avg60", "avg300", "total_us")
    AVG10_FIELD_NUMBER: _ClassVar[int]
    AVG60_FIELD_NUMBER: _ClassVar[int]
    AVG300_FIELD_NUMBER: _ClassVar[int]
    TOTAL_US_FIELD_NUMBER: _ClassVar[int]
    avg10: float
    avg60: float
    avg300: float
    total_us: int
    def __init__(self, avg10: _Optional[float] = ..., avg60: _Optional[float] = ..., avg300: _Optional[float] = ..., total_us: _Optional[int] = ...) -> None: ...

class BuddyInfo(_message.Message):
    __slots__ = ("page_size_bytes", "free_blocks")
    PAGE_SIZE_BYTES_FIELD_NUMBER: _ClassVar[int]
    FREE_BLOCKS_FIELD_NUMBER: _ClassVar[int]
    page_size_bytes: int
    free_blocks: _containers.RepeatedScalarFieldContainer[int]
    def __init__(self, page_size_bytes: _Optional[int] = ..., free_blocks: _Optional[_Iterable[int]] = ...) -> None: ...

class InstallBundle(_message.Message):
    __slots__ = ("tarball", "dir_name", "version", "retry_failed")
    TARBALL_FIELD_NUMBER: _ClassVar[int]
    DIR_NAME_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    RETRY_FAILED_FIELD_NUMBER: _ClassVar[int]
    tarball: bytes
    dir_name: str
    version: str
    retry_failed: bool
    def __init__(self, tarball: _Optional[bytes] = ..., dir_name: _Optional[str] = ..., version: _Optional[str] = ..., retry_failed: _Optional[bool] = ...) -> None: ...

class BundleInstalled(_message.Message):
    __slots__ = ("version", "path", "restarting")
    VERSION_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    RESTARTING_FIELD_NUMBER: _ClassVar[int]
    version: str
    path: str
    restarting: bool
    def __init__(self, version: _Optional[str] = ..., path: _Optional[str] = ..., restarting: _Optional[bool] = ...) -> None: ...

class CheckNode(_message.Message):
    __slots__ = ("checks", "ports", "netdevs", "ibdevs", "paths", "disk_headroom", "shape_fragmented_below_percent", "shape_min_free_bytes", "shape_huge_block_bytes")
    CHECKS_FIELD_NUMBER: _ClassVar[int]
    PORTS_FIELD_NUMBER: _ClassVar[int]
    NETDEVS_FIELD_NUMBER: _ClassVar[int]
    IBDEVS_FIELD_NUMBER: _ClassVar[int]
    PATHS_FIELD_NUMBER: _ClassVar[int]
    DISK_HEADROOM_FIELD_NUMBER: _ClassVar[int]
    SHAPE_FRAGMENTED_BELOW_PERCENT_FIELD_NUMBER: _ClassVar[int]
    SHAPE_MIN_FREE_BYTES_FIELD_NUMBER: _ClassVar[int]
    SHAPE_HUGE_BLOCK_BYTES_FIELD_NUMBER: _ClassVar[int]
    checks: _containers.RepeatedScalarFieldContainer[str]
    ports: _containers.RepeatedCompositeFieldContainer[WantedPort]
    netdevs: _containers.RepeatedScalarFieldContainer[str]
    ibdevs: _containers.RepeatedScalarFieldContainer[str]
    paths: _containers.RepeatedCompositeFieldContainer[WantedPath]
    disk_headroom: float
    shape_fragmented_below_percent: float
    shape_min_free_bytes: int
    shape_huge_block_bytes: int
    def __init__(self, checks: _Optional[_Iterable[str]] = ..., ports: _Optional[_Iterable[_Union[WantedPort, _Mapping]]] = ..., netdevs: _Optional[_Iterable[str]] = ..., ibdevs: _Optional[_Iterable[str]] = ..., paths: _Optional[_Iterable[_Union[WantedPath, _Mapping]]] = ..., disk_headroom: _Optional[float] = ..., shape_fragmented_below_percent: _Optional[float] = ..., shape_min_free_bytes: _Optional[int] = ..., shape_huge_block_bytes: _Optional[int] = ...) -> None: ...

class WantedPort(_message.Message):
    __slots__ = ("port", "role", "fatal")
    PORT_FIELD_NUMBER: _ClassVar[int]
    ROLE_FIELD_NUMBER: _ClassVar[int]
    FATAL_FIELD_NUMBER: _ClassVar[int]
    port: int
    role: str
    fatal: bool
    def __init__(self, port: _Optional[int] = ..., role: _Optional[str] = ..., fatal: _Optional[bool] = ...) -> None: ...

class WantedPath(_message.Message):
    __slots__ = ("path", "role", "need_bytes")
    PATH_FIELD_NUMBER: _ClassVar[int]
    ROLE_FIELD_NUMBER: _ClassVar[int]
    NEED_BYTES_FIELD_NUMBER: _ClassVar[int]
    path: str
    role: str
    need_bytes: int
    def __init__(self, path: _Optional[str] = ..., role: _Optional[str] = ..., need_bytes: _Optional[int] = ...) -> None: ...

class Reading(_message.Message):
    __slots__ = ("name", "integer", "number", "text", "flag", "list")
    NAME_FIELD_NUMBER: _ClassVar[int]
    INTEGER_FIELD_NUMBER: _ClassVar[int]
    NUMBER_FIELD_NUMBER: _ClassVar[int]
    TEXT_FIELD_NUMBER: _ClassVar[int]
    FLAG_FIELD_NUMBER: _ClassVar[int]
    LIST_FIELD_NUMBER: _ClassVar[int]
    name: str
    integer: int
    number: float
    text: str
    flag: bool
    list: StringList
    def __init__(self, name: _Optional[str] = ..., integer: _Optional[int] = ..., number: _Optional[float] = ..., text: _Optional[str] = ..., flag: _Optional[bool] = ..., list: _Optional[_Union[StringList, _Mapping]] = ...) -> None: ...

class CheckFinding(_message.Message):
    __slots__ = ("check", "kind", "status", "reason_code", "subject", "readings")
    CHECK_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    REASON_CODE_FIELD_NUMBER: _ClassVar[int]
    SUBJECT_FIELD_NUMBER: _ClassVar[int]
    READINGS_FIELD_NUMBER: _ClassVar[int]
    check: str
    kind: str
    status: str
    reason_code: str
    subject: str
    readings: _containers.RepeatedCompositeFieldContainer[Reading]
    def __init__(self, check: _Optional[str] = ..., kind: _Optional[str] = ..., status: _Optional[str] = ..., reason_code: _Optional[str] = ..., subject: _Optional[str] = ..., readings: _Optional[_Iterable[_Union[Reading, _Mapping]]] = ...) -> None: ...

class GpuReading(_message.Message):
    __slots__ = ("index", "name", "memory_total_mib", "memory_free_mib")
    INDEX_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    MEMORY_TOTAL_MIB_FIELD_NUMBER: _ClassVar[int]
    MEMORY_FREE_MIB_FIELD_NUMBER: _ClassVar[int]
    index: int
    name: str
    memory_total_mib: int
    memory_free_mib: int
    def __init__(self, index: _Optional[int] = ..., name: _Optional[str] = ..., memory_total_mib: _Optional[int] = ..., memory_free_mib: _Optional[int] = ...) -> None: ...

class NodeChecks(_message.Message):
    __slots__ = ("findings", "runtime", "storage_root", "gpus", "mem_total_bytes", "mem_available_bytes", "listening_read", "listening", "roce_links", "interfaces")
    FINDINGS_FIELD_NUMBER: _ClassVar[int]
    RUNTIME_FIELD_NUMBER: _ClassVar[int]
    STORAGE_ROOT_FIELD_NUMBER: _ClassVar[int]
    GPUS_FIELD_NUMBER: _ClassVar[int]
    MEM_TOTAL_BYTES_FIELD_NUMBER: _ClassVar[int]
    MEM_AVAILABLE_BYTES_FIELD_NUMBER: _ClassVar[int]
    LISTENING_READ_FIELD_NUMBER: _ClassVar[int]
    LISTENING_FIELD_NUMBER: _ClassVar[int]
    ROCE_LINKS_FIELD_NUMBER: _ClassVar[int]
    INTERFACES_FIELD_NUMBER: _ClassVar[int]
    findings: _containers.RepeatedCompositeFieldContainer[CheckFinding]
    runtime: str
    storage_root: str
    gpus: _containers.RepeatedCompositeFieldContainer[GpuReading]
    mem_total_bytes: int
    mem_available_bytes: int
    listening_read: bool
    listening: _containers.RepeatedScalarFieldContainer[int]
    roce_links: _containers.RepeatedCompositeFieldContainer[RoceLink]
    interfaces: _containers.RepeatedCompositeFieldContainer[NetworkInterface]
    def __init__(self, findings: _Optional[_Iterable[_Union[CheckFinding, _Mapping]]] = ..., runtime: _Optional[str] = ..., storage_root: _Optional[str] = ..., gpus: _Optional[_Iterable[_Union[GpuReading, _Mapping]]] = ..., mem_total_bytes: _Optional[int] = ..., mem_available_bytes: _Optional[int] = ..., listening_read: _Optional[bool] = ..., listening: _Optional[_Iterable[int]] = ..., roce_links: _Optional[_Iterable[_Union[RoceLink, _Mapping]]] = ..., interfaces: _Optional[_Iterable[_Union[NetworkInterface, _Mapping]]] = ...) -> None: ...

class Diagnose(_message.Message):
    __slots__ = ("tier", "checks", "unit", "identity_dirs", "peers", "cache_dirs", "tunings", "counters", "model_dir", "swap_baseline")
    TIER_FIELD_NUMBER: _ClassVar[int]
    CHECKS_FIELD_NUMBER: _ClassVar[int]
    UNIT_FIELD_NUMBER: _ClassVar[int]
    IDENTITY_DIRS_FIELD_NUMBER: _ClassVar[int]
    PEERS_FIELD_NUMBER: _ClassVar[int]
    CACHE_DIRS_FIELD_NUMBER: _ClassVar[int]
    TUNINGS_FIELD_NUMBER: _ClassVar[int]
    COUNTERS_FIELD_NUMBER: _ClassVar[int]
    MODEL_DIR_FIELD_NUMBER: _ClassVar[int]
    SWAP_BASELINE_FIELD_NUMBER: _ClassVar[int]
    tier: str
    checks: _containers.RepeatedScalarFieldContainer[str]
    unit: str
    identity_dirs: _containers.RepeatedScalarFieldContainer[str]
    peers: _containers.RepeatedScalarFieldContainer[str]
    cache_dirs: _containers.RepeatedScalarFieldContainer[str]
    tunings: _containers.RepeatedCompositeFieldContainer[TuningRead]
    counters: _containers.RepeatedScalarFieldContainer[str]
    model_dir: str
    swap_baseline: bool
    def __init__(self, tier: _Optional[str] = ..., checks: _Optional[_Iterable[str]] = ..., unit: _Optional[str] = ..., identity_dirs: _Optional[_Iterable[str]] = ..., peers: _Optional[_Iterable[str]] = ..., cache_dirs: _Optional[_Iterable[str]] = ..., tunings: _Optional[_Iterable[_Union[TuningRead, _Mapping]]] = ..., counters: _Optional[_Iterable[str]] = ..., model_dir: _Optional[str] = ..., swap_baseline: _Optional[bool] = ...) -> None: ...

class TuningRead(_message.Message):
    __slots__ = ("id", "units", "also")
    ID_FIELD_NUMBER: _ClassVar[int]
    UNITS_FIELD_NUMBER: _ClassVar[int]
    ALSO_FIELD_NUMBER: _ClassVar[int]
    id: str
    units: _containers.RepeatedScalarFieldContainer[str]
    also: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, id: _Optional[str] = ..., units: _Optional[_Iterable[str]] = ..., also: _Optional[_Iterable[str]] = ...) -> None: ...

class Diagnosis(_message.Message):
    __slots__ = ("findings",)
    FINDINGS_FIELD_NUMBER: _ClassVar[int]
    findings: _containers.RepeatedCompositeFieldContainer[CheckFinding]
    def __init__(self, findings: _Optional[_Iterable[_Union[CheckFinding, _Mapping]]] = ...) -> None: ...

class ScanCache(_message.Message):
    __slots__ = ("paths",)
    PATHS_FIELD_NUMBER: _ClassVar[int]
    paths: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, paths: _Optional[_Iterable[str]] = ...) -> None: ...

class CacheScan(_message.Message):
    __slots__ = ("dirs",)
    DIRS_FIELD_NUMBER: _ClassVar[int]
    dirs: _containers.RepeatedCompositeFieldContainer[CacheDir]
    def __init__(self, dirs: _Optional[_Iterable[_Union[CacheDir, _Mapping]]] = ...) -> None: ...

class CacheDir(_message.Message):
    __slots__ = ("path", "exists", "bytes", "files", "error", "truncated")
    PATH_FIELD_NUMBER: _ClassVar[int]
    EXISTS_FIELD_NUMBER: _ClassVar[int]
    BYTES_FIELD_NUMBER: _ClassVar[int]
    FILES_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    TRUNCATED_FIELD_NUMBER: _ClassVar[int]
    path: str
    exists: bool
    bytes: int
    files: int
    error: str
    truncated: bool
    def __init__(self, path: _Optional[str] = ..., exists: _Optional[bool] = ..., bytes: _Optional[int] = ..., files: _Optional[int] = ..., error: _Optional[str] = ..., truncated: _Optional[bool] = ...) -> None: ...

class CleanCache(_message.Message):
    __slots__ = ("paths", "include_hub")
    PATHS_FIELD_NUMBER: _ClassVar[int]
    INCLUDE_HUB_FIELD_NUMBER: _ClassVar[int]
    paths: _containers.RepeatedScalarFieldContainer[str]
    include_hub: bool
    def __init__(self, paths: _Optional[_Iterable[str]] = ..., include_hub: _Optional[bool] = ...) -> None: ...

class CacheClean(_message.Message):
    __slots__ = ("results",)
    RESULTS_FIELD_NUMBER: _ClassVar[int]
    results: _containers.RepeatedCompositeFieldContainer[CacheDirResult]
    def __init__(self, results: _Optional[_Iterable[_Union[CacheDirResult, _Mapping]]] = ...) -> None: ...

class CacheDirResult(_message.Message):
    __slots__ = ("path", "removed", "freed_bytes", "error")
    PATH_FIELD_NUMBER: _ClassVar[int]
    REMOVED_FIELD_NUMBER: _ClassVar[int]
    FREED_BYTES_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    path: str
    removed: bool
    freed_bytes: int
    error: str
    def __init__(self, path: _Optional[str] = ..., removed: _Optional[bool] = ..., freed_bytes: _Optional[int] = ..., error: _Optional[str] = ...) -> None: ...

class CompactMemory(_message.Message):
    __slots__ = ("drop_caches", "skip_compaction")
    DROP_CACHES_FIELD_NUMBER: _ClassVar[int]
    SKIP_COMPACTION_FIELD_NUMBER: _ClassVar[int]
    drop_caches: bool
    skip_compaction: bool
    def __init__(self, drop_caches: _Optional[bool] = ..., skip_compaction: _Optional[bool] = ...) -> None: ...

class MemoryCompaction(_message.Message):
    __slots__ = ("before", "after", "dropped_caches", "compacted", "detail", "via")
    BEFORE_FIELD_NUMBER: _ClassVar[int]
    AFTER_FIELD_NUMBER: _ClassVar[int]
    DROPPED_CACHES_FIELD_NUMBER: _ClassVar[int]
    COMPACTED_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    VIA_FIELD_NUMBER: _ClassVar[int]
    before: BuddyInfo
    after: BuddyInfo
    dropped_caches: bool
    compacted: bool
    detail: str
    via: str
    def __init__(self, before: _Optional[_Union[BuddyInfo, _Mapping]] = ..., after: _Optional[_Union[BuddyInfo, _Mapping]] = ..., dropped_caches: _Optional[bool] = ..., compacted: _Optional[bool] = ..., detail: _Optional[str] = ..., via: _Optional[str] = ...) -> None: ...

class ConfigureFabric(_message.Message):
    __slots__ = ("interfaces", "peers")
    INTERFACES_FIELD_NUMBER: _ClassVar[int]
    PEERS_FIELD_NUMBER: _ClassVar[int]
    interfaces: _containers.RepeatedCompositeFieldContainer[FabricInterface]
    peers: _containers.RepeatedCompositeFieldContainer[FabricPeer]
    def __init__(self, interfaces: _Optional[_Iterable[_Union[FabricInterface, _Mapping]]] = ..., peers: _Optional[_Iterable[_Union[FabricPeer, _Mapping]]] = ...) -> None: ...

class FabricInterface(_message.Message):
    __slots__ = ("netdev", "connection_name", "cidr", "mtu")
    NETDEV_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_NAME_FIELD_NUMBER: _ClassVar[int]
    CIDR_FIELD_NUMBER: _ClassVar[int]
    MTU_FIELD_NUMBER: _ClassVar[int]
    netdev: str
    connection_name: str
    cidr: str
    mtu: int
    def __init__(self, netdev: _Optional[str] = ..., connection_name: _Optional[str] = ..., cidr: _Optional[str] = ..., mtu: _Optional[int] = ...) -> None: ...

class FabricPeer(_message.Message):
    __slots__ = ("netdev", "address")
    NETDEV_FIELD_NUMBER: _ClassVar[int]
    ADDRESS_FIELD_NUMBER: _ClassVar[int]
    netdev: str
    address: str
    def __init__(self, netdev: _Optional[str] = ..., address: _Optional[str] = ...) -> None: ...

class FabricResult(_message.Message):
    __slots__ = ("ports", "pings", "steps", "via", "error", "changed")
    PORTS_FIELD_NUMBER: _ClassVar[int]
    PINGS_FIELD_NUMBER: _ClassVar[int]
    STEPS_FIELD_NUMBER: _ClassVar[int]
    VIA_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    CHANGED_FIELD_NUMBER: _ClassVar[int]
    ports: _containers.RepeatedCompositeFieldContainer[FabricPortState]
    pings: _containers.RepeatedCompositeFieldContainer[FabricPing]
    steps: _containers.RepeatedScalarFieldContainer[str]
    via: str
    error: str
    changed: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, ports: _Optional[_Iterable[_Union[FabricPortState, _Mapping]]] = ..., pings: _Optional[_Iterable[_Union[FabricPing, _Mapping]]] = ..., steps: _Optional[_Iterable[str]] = ..., via: _Optional[str] = ..., error: _Optional[str] = ..., changed: _Optional[_Iterable[str]] = ...) -> None: ...

class FabricPortState(_message.Message):
    __slots__ = ("netdev", "cidr", "address_ok", "mtu", "mtu_ok")
    NETDEV_FIELD_NUMBER: _ClassVar[int]
    CIDR_FIELD_NUMBER: _ClassVar[int]
    ADDRESS_OK_FIELD_NUMBER: _ClassVar[int]
    MTU_FIELD_NUMBER: _ClassVar[int]
    MTU_OK_FIELD_NUMBER: _ClassVar[int]
    netdev: str
    cidr: str
    address_ok: bool
    mtu: int
    mtu_ok: bool
    def __init__(self, netdev: _Optional[str] = ..., cidr: _Optional[str] = ..., address_ok: _Optional[bool] = ..., mtu: _Optional[int] = ..., mtu_ok: _Optional[bool] = ...) -> None: ...

class FabricPing(_message.Message):
    __slots__ = ("netdev", "address", "reachable")
    NETDEV_FIELD_NUMBER: _ClassVar[int]
    ADDRESS_FIELD_NUMBER: _ClassVar[int]
    REACHABLE_FIELD_NUMBER: _ClassVar[int]
    netdev: str
    address: str
    reachable: bool
    def __init__(self, netdev: _Optional[str] = ..., address: _Optional[str] = ..., reachable: _Optional[bool] = ...) -> None: ...

class TerminateProcess(_message.Message):
    __slots__ = ("pid", "force")
    PID_FIELD_NUMBER: _ClassVar[int]
    FORCE_FIELD_NUMBER: _ClassVar[int]
    pid: int
    force: bool
    def __init__(self, pid: _Optional[int] = ..., force: _Optional[bool] = ...) -> None: ...

class ProcessTermination(_message.Message):
    __slots__ = ("terminated", "detail")
    TERMINATED_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    terminated: bool
    detail: str
    def __init__(self, terminated: _Optional[bool] = ..., detail: _Optional[str] = ...) -> None: ...

class SnapshotFile(_message.Message):
    __slots__ = ("path", "size_bytes", "sha256", "is_symlink", "resolved")
    PATH_FIELD_NUMBER: _ClassVar[int]
    SIZE_BYTES_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    IS_SYMLINK_FIELD_NUMBER: _ClassVar[int]
    RESOLVED_FIELD_NUMBER: _ClassVar[int]
    path: str
    size_bytes: int
    sha256: str
    is_symlink: bool
    resolved: bool
    def __init__(self, path: _Optional[str] = ..., size_bytes: _Optional[int] = ..., sha256: _Optional[str] = ..., is_symlink: _Optional[bool] = ..., resolved: _Optional[bool] = ...) -> None: ...

class SnapshotListing(_message.Message):
    __slots__ = ("revision", "present", "files", "bytes_present", "marker_json", "incomplete_bytes")
    REVISION_FIELD_NUMBER: _ClassVar[int]
    PRESENT_FIELD_NUMBER: _ClassVar[int]
    FILES_FIELD_NUMBER: _ClassVar[int]
    BYTES_PRESENT_FIELD_NUMBER: _ClassVar[int]
    MARKER_JSON_FIELD_NUMBER: _ClassVar[int]
    INCOMPLETE_BYTES_FIELD_NUMBER: _ClassVar[int]
    revision: str
    present: bool
    files: _containers.RepeatedCompositeFieldContainer[SnapshotFile]
    bytes_present: int
    marker_json: str
    incomplete_bytes: int
    def __init__(self, revision: _Optional[str] = ..., present: _Optional[bool] = ..., files: _Optional[_Iterable[_Union[SnapshotFile, _Mapping]]] = ..., bytes_present: _Optional[int] = ..., marker_json: _Optional[str] = ..., incomplete_bytes: _Optional[int] = ...) -> None: ...

class SnapshotRemoval(_message.Message):
    __slots__ = ("removed", "freed_bytes", "paths", "left_behind")
    REMOVED_FIELD_NUMBER: _ClassVar[int]
    FREED_BYTES_FIELD_NUMBER: _ClassVar[int]
    PATHS_FIELD_NUMBER: _ClassVar[int]
    LEFT_BEHIND_FIELD_NUMBER: _ClassVar[int]
    removed: bool
    freed_bytes: int
    paths: _containers.RepeatedScalarFieldContainer[str]
    left_behind: str
    def __init__(self, removed: _Optional[bool] = ..., freed_bytes: _Optional[int] = ..., paths: _Optional[_Iterable[str]] = ..., left_behind: _Optional[str] = ...) -> None: ...

class NodeFacts(_message.Message):
    __slots__ = ("hostname", "boot_id", "machine_id", "os_release", "kernel", "agent_version", "docker_version", "cpu_count", "memory_bytes", "gpu_count", "interfaces", "infiniband_interfaces", "hardware_fingerprint", "roce_links", "binary_sha256", "stable_fingerprint", "container_runtime", "runtime_version", "rootless", "cdi_devices", "platform", "fingerprint_version", "fingerprint_v2", "outbound", "helper_staged_sha256", "helper_staged_runs", "helper_units", "helper_stage_reason", "helper_stage_signed", "capabilities", "home", "gpu_kind", "gpu_model", "gpu_cores", "container_runtime_unknown", "rolled_back_sha256", "rolled_back_version", "nofile_hard")
    HOSTNAME_FIELD_NUMBER: _ClassVar[int]
    BOOT_ID_FIELD_NUMBER: _ClassVar[int]
    MACHINE_ID_FIELD_NUMBER: _ClassVar[int]
    OS_RELEASE_FIELD_NUMBER: _ClassVar[int]
    KERNEL_FIELD_NUMBER: _ClassVar[int]
    AGENT_VERSION_FIELD_NUMBER: _ClassVar[int]
    DOCKER_VERSION_FIELD_NUMBER: _ClassVar[int]
    CPU_COUNT_FIELD_NUMBER: _ClassVar[int]
    MEMORY_BYTES_FIELD_NUMBER: _ClassVar[int]
    GPU_COUNT_FIELD_NUMBER: _ClassVar[int]
    INTERFACES_FIELD_NUMBER: _ClassVar[int]
    INFINIBAND_INTERFACES_FIELD_NUMBER: _ClassVar[int]
    HARDWARE_FINGERPRINT_FIELD_NUMBER: _ClassVar[int]
    ROCE_LINKS_FIELD_NUMBER: _ClassVar[int]
    BINARY_SHA256_FIELD_NUMBER: _ClassVar[int]
    STABLE_FINGERPRINT_FIELD_NUMBER: _ClassVar[int]
    CONTAINER_RUNTIME_FIELD_NUMBER: _ClassVar[int]
    RUNTIME_VERSION_FIELD_NUMBER: _ClassVar[int]
    ROOTLESS_FIELD_NUMBER: _ClassVar[int]
    CDI_DEVICES_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_FIELD_NUMBER: _ClassVar[int]
    FINGERPRINT_VERSION_FIELD_NUMBER: _ClassVar[int]
    FINGERPRINT_V2_FIELD_NUMBER: _ClassVar[int]
    OUTBOUND_FIELD_NUMBER: _ClassVar[int]
    HELPER_STAGED_SHA256_FIELD_NUMBER: _ClassVar[int]
    HELPER_STAGED_RUNS_FIELD_NUMBER: _ClassVar[int]
    HELPER_UNITS_FIELD_NUMBER: _ClassVar[int]
    HELPER_STAGE_REASON_FIELD_NUMBER: _ClassVar[int]
    HELPER_STAGE_SIGNED_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    HOME_FIELD_NUMBER: _ClassVar[int]
    GPU_KIND_FIELD_NUMBER: _ClassVar[int]
    GPU_MODEL_FIELD_NUMBER: _ClassVar[int]
    GPU_CORES_FIELD_NUMBER: _ClassVar[int]
    CONTAINER_RUNTIME_UNKNOWN_FIELD_NUMBER: _ClassVar[int]
    ROLLED_BACK_SHA256_FIELD_NUMBER: _ClassVar[int]
    ROLLED_BACK_VERSION_FIELD_NUMBER: _ClassVar[int]
    NOFILE_HARD_FIELD_NUMBER: _ClassVar[int]
    hostname: str
    boot_id: str
    machine_id: str
    os_release: str
    kernel: str
    agent_version: str
    docker_version: str
    cpu_count: int
    memory_bytes: int
    gpu_count: int
    interfaces: _containers.RepeatedCompositeFieldContainer[NetworkInterface]
    infiniband_interfaces: _containers.RepeatedScalarFieldContainer[str]
    hardware_fingerprint: str
    roce_links: _containers.RepeatedCompositeFieldContainer[RoceLink]
    binary_sha256: str
    stable_fingerprint: str
    container_runtime: str
    runtime_version: str
    rootless: bool
    cdi_devices: _containers.RepeatedScalarFieldContainer[str]
    platform: str
    fingerprint_version: int
    fingerprint_v2: str
    outbound: OutboundReach
    helper_staged_sha256: str
    helper_staged_runs: bool
    helper_units: _containers.RepeatedCompositeFieldContainer[UnitStatus]
    helper_stage_reason: str
    helper_stage_signed: bool
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    home: str
    gpu_kind: str
    gpu_model: str
    gpu_cores: int
    container_runtime_unknown: str
    rolled_back_sha256: str
    rolled_back_version: str
    nofile_hard: int
    def __init__(self, hostname: _Optional[str] = ..., boot_id: _Optional[str] = ..., machine_id: _Optional[str] = ..., os_release: _Optional[str] = ..., kernel: _Optional[str] = ..., agent_version: _Optional[str] = ..., docker_version: _Optional[str] = ..., cpu_count: _Optional[int] = ..., memory_bytes: _Optional[int] = ..., gpu_count: _Optional[int] = ..., interfaces: _Optional[_Iterable[_Union[NetworkInterface, _Mapping]]] = ..., infiniband_interfaces: _Optional[_Iterable[str]] = ..., hardware_fingerprint: _Optional[str] = ..., roce_links: _Optional[_Iterable[_Union[RoceLink, _Mapping]]] = ..., binary_sha256: _Optional[str] = ..., stable_fingerprint: _Optional[str] = ..., container_runtime: _Optional[str] = ..., runtime_version: _Optional[str] = ..., rootless: _Optional[bool] = ..., cdi_devices: _Optional[_Iterable[str]] = ..., platform: _Optional[str] = ..., fingerprint_version: _Optional[int] = ..., fingerprint_v2: _Optional[str] = ..., outbound: _Optional[_Union[OutboundReach, _Mapping]] = ..., helper_staged_sha256: _Optional[str] = ..., helper_staged_runs: _Optional[bool] = ..., helper_units: _Optional[_Iterable[_Union[UnitStatus, _Mapping]]] = ..., helper_stage_reason: _Optional[str] = ..., helper_stage_signed: _Optional[bool] = ..., capabilities: _Optional[_Iterable[str]] = ..., home: _Optional[str] = ..., gpu_kind: _Optional[str] = ..., gpu_model: _Optional[str] = ..., gpu_cores: _Optional[int] = ..., container_runtime_unknown: _Optional[str] = ..., rolled_back_sha256: _Optional[str] = ..., rolled_back_version: _Optional[str] = ..., nofile_hard: _Optional[int] = ...) -> None: ...

class InvokeHelper(_message.Message):
    __slots__ = ("unit", "request")
    UNIT_FIELD_NUMBER: _ClassVar[int]
    REQUEST_FIELD_NUMBER: _ClassVar[int]
    unit: _helper_pb2.Unit
    request: bytes
    def __init__(self, unit: _Optional[_Union[_helper_pb2.Unit, str]] = ..., request: _Optional[bytes] = ...) -> None: ...

class HelperAnswer(_message.Message):
    __slots__ = ("reply",)
    REPLY_FIELD_NUMBER: _ClassVar[int]
    reply: bytes
    def __init__(self, reply: _Optional[bytes] = ...) -> None: ...

class GetHelperStatus(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class UnitStatus(_message.Message):
    __slots__ = ("unit", "state", "version", "binary_sha256", "protocol_version", "capabilities", "unavailable", "detail", "update_mode")
    class State(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        UNKNOWN: _ClassVar[UnitStatus.State]
        RUNNING: _ClassVar[UnitStatus.State]
        STOPPED: _ClassVar[UnitStatus.State]
        ABSENT: _ClassVar[UnitStatus.State]
        INCOMPATIBLE: _ClassVar[UnitStatus.State]
        REFUSED: _ClassVar[UnitStatus.State]
    UNKNOWN: UnitStatus.State
    RUNNING: UnitStatus.State
    STOPPED: UnitStatus.State
    ABSENT: UnitStatus.State
    INCOMPATIBLE: UnitStatus.State
    REFUSED: UnitStatus.State
    UNIT_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    BINARY_SHA256_FIELD_NUMBER: _ClassVar[int]
    PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    UNAVAILABLE_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    UPDATE_MODE_FIELD_NUMBER: _ClassVar[int]
    unit: _helper_pb2.Unit
    state: UnitStatus.State
    version: str
    binary_sha256: str
    protocol_version: int
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    unavailable: _containers.RepeatedCompositeFieldContainer[_helper_pb2.Unavailable]
    detail: str
    update_mode: str
    def __init__(self, unit: _Optional[_Union[_helper_pb2.Unit, str]] = ..., state: _Optional[_Union[UnitStatus.State, str]] = ..., version: _Optional[str] = ..., binary_sha256: _Optional[str] = ..., protocol_version: _Optional[int] = ..., capabilities: _Optional[_Iterable[str]] = ..., unavailable: _Optional[_Iterable[_Union[_helper_pb2.Unavailable, _Mapping]]] = ..., detail: _Optional[str] = ..., update_mode: _Optional[str] = ...) -> None: ...

class HelperStatus(_message.Message):
    __slots__ = ("units",)
    UNITS_FIELD_NUMBER: _ClassVar[int]
    units: _containers.RepeatedCompositeFieldContainer[UnitStatus]
    def __init__(self, units: _Optional[_Iterable[_Union[UnitStatus, _Mapping]]] = ...) -> None: ...

class StampedHostEvent(_message.Message):
    __slots__ = ("seq", "event", "source", "source_epoch", "source_seq")
    SEQ_FIELD_NUMBER: _ClassVar[int]
    EVENT_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    SOURCE_EPOCH_FIELD_NUMBER: _ClassVar[int]
    SOURCE_SEQ_FIELD_NUMBER: _ClassVar[int]
    seq: int
    event: _helper_pb2.HostEvent
    source: str
    source_epoch: int
    source_seq: int
    def __init__(self, seq: _Optional[int] = ..., event: _Optional[_Union[_helper_pb2.HostEvent, _Mapping]] = ..., source: _Optional[str] = ..., source_epoch: _Optional[int] = ..., source_seq: _Optional[int] = ...) -> None: ...

class GetHostEvents(_message.Message):
    __slots__ = ("after_seq", "max", "boot_epoch")
    AFTER_SEQ_FIELD_NUMBER: _ClassVar[int]
    MAX_FIELD_NUMBER: _ClassVar[int]
    BOOT_EPOCH_FIELD_NUMBER: _ClassVar[int]
    after_seq: int
    max: int
    boot_epoch: int
    def __init__(self, after_seq: _Optional[int] = ..., max: _Optional[int] = ..., boot_epoch: _Optional[int] = ...) -> None: ...

class HostEvents(_message.Message):
    __slots__ = ("events", "next_seq", "boot_epoch", "gap", "sources")
    EVENTS_FIELD_NUMBER: _ClassVar[int]
    NEXT_SEQ_FIELD_NUMBER: _ClassVar[int]
    BOOT_EPOCH_FIELD_NUMBER: _ClassVar[int]
    GAP_FIELD_NUMBER: _ClassVar[int]
    SOURCES_FIELD_NUMBER: _ClassVar[int]
    events: _containers.RepeatedCompositeFieldContainer[StampedHostEvent]
    next_seq: int
    boot_epoch: int
    gap: bool
    sources: _containers.RepeatedCompositeFieldContainer[HostEventSource]
    def __init__(self, events: _Optional[_Iterable[_Union[StampedHostEvent, _Mapping]]] = ..., next_seq: _Optional[int] = ..., boot_epoch: _Optional[int] = ..., gap: _Optional[bool] = ..., sources: _Optional[_Iterable[_Union[HostEventSource, _Mapping]]] = ...) -> None: ...

class HostEventSource(_message.Message):
    __slots__ = ("source", "state", "reason")
    class State(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        STATE_UNKNOWN: _ClassVar[HostEventSource.State]
        WATCHING: _ClassVar[HostEventSource.State]
        NOT_WATCHING: _ClassVar[HostEventSource.State]
    STATE_UNKNOWN: HostEventSource.State
    WATCHING: HostEventSource.State
    NOT_WATCHING: HostEventSource.State
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    source: str
    state: HostEventSource.State
    reason: str
    def __init__(self, source: _Optional[str] = ..., state: _Optional[_Union[HostEventSource.State, str]] = ..., reason: _Optional[str] = ...) -> None: ...

class ProbeServeProcess(_message.Message):
    __slots__ = ("container", "patterns")
    CONTAINER_FIELD_NUMBER: _ClassVar[int]
    PATTERNS_FIELD_NUMBER: _ClassVar[int]
    container: str
    patterns: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, container: _Optional[str] = ..., patterns: _Optional[_Iterable[str]] = ...) -> None: ...

class ServeProcessProbe(_message.Message):
    __slots__ = ("answered", "alive", "detail")
    ANSWERED_FIELD_NUMBER: _ClassVar[int]
    ALIVE_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    answered: bool
    alive: bool
    detail: str
    def __init__(self, answered: _Optional[bool] = ..., alive: _Optional[bool] = ..., detail: _Optional[str] = ...) -> None: ...

class ProbeOutbound(_message.Message):
    __slots__ = ("registries", "periodic", "hf_endpoints", "stop")
    REGISTRIES_FIELD_NUMBER: _ClassVar[int]
    PERIODIC_FIELD_NUMBER: _ClassVar[int]
    HF_ENDPOINTS_FIELD_NUMBER: _ClassVar[int]
    STOP_FIELD_NUMBER: _ClassVar[int]
    registries: _containers.RepeatedScalarFieldContainer[str]
    periodic: bool
    hf_endpoints: _containers.RepeatedScalarFieldContainer[str]
    stop: bool
    def __init__(self, registries: _Optional[_Iterable[str]] = ..., periodic: _Optional[bool] = ..., hf_endpoints: _Optional[_Iterable[str]] = ..., stop: _Optional[bool] = ...) -> None: ...

class OutboundReach(_message.Message):
    __slots__ = ("huggingface", "registries", "checked_unix", "via_proxy", "hubs", "age_seconds")
    HUGGINGFACE_FIELD_NUMBER: _ClassVar[int]
    REGISTRIES_FIELD_NUMBER: _ClassVar[int]
    CHECKED_UNIX_FIELD_NUMBER: _ClassVar[int]
    VIA_PROXY_FIELD_NUMBER: _ClassVar[int]
    HUBS_FIELD_NUMBER: _ClassVar[int]
    AGE_SECONDS_FIELD_NUMBER: _ClassVar[int]
    huggingface: str
    registries: _containers.RepeatedCompositeFieldContainer[RegistryReach]
    checked_unix: int
    via_proxy: bool
    hubs: _containers.RepeatedCompositeFieldContainer[RegistryReach]
    age_seconds: int
    def __init__(self, huggingface: _Optional[str] = ..., registries: _Optional[_Iterable[_Union[RegistryReach, _Mapping]]] = ..., checked_unix: _Optional[int] = ..., via_proxy: _Optional[bool] = ..., hubs: _Optional[_Iterable[_Union[RegistryReach, _Mapping]]] = ..., age_seconds: _Optional[int] = ...) -> None: ...

class RegistryReach(_message.Message):
    __slots__ = ("host", "state", "detail")
    HOST_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    host: str
    state: str
    detail: str
    def __init__(self, host: _Optional[str] = ..., state: _Optional[str] = ..., detail: _Optional[str] = ...) -> None: ...

class RoceLink(_message.Message):
    __slots__ = ("hca", "netdev", "is_up")
    HCA_FIELD_NUMBER: _ClassVar[int]
    NETDEV_FIELD_NUMBER: _ClassVar[int]
    IS_UP_FIELD_NUMBER: _ClassVar[int]
    hca: str
    netdev: str
    is_up: bool
    def __init__(self, hca: _Optional[str] = ..., netdev: _Optional[str] = ..., is_up: _Optional[bool] = ...) -> None: ...

class NetworkInterface(_message.Message):
    __slots__ = ("name", "ip", "mtu", "is_up", "type", "prefix_length")
    NAME_FIELD_NUMBER: _ClassVar[int]
    IP_FIELD_NUMBER: _ClassVar[int]
    MTU_FIELD_NUMBER: _ClassVar[int]
    IS_UP_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    PREFIX_LENGTH_FIELD_NUMBER: _ClassVar[int]
    name: str
    ip: str
    mtu: int
    is_up: bool
    type: str
    prefix_length: int
    def __init__(self, name: _Optional[str] = ..., ip: _Optional[str] = ..., mtu: _Optional[int] = ..., is_up: _Optional[bool] = ..., type: _Optional[str] = ..., prefix_length: _Optional[int] = ...) -> None: ...
