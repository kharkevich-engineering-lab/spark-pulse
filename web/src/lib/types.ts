export interface RecipeDownloadPart {
  role: "model" | "draft" | "mmproj";
  repo: string;
  bytes: number | null;
}

/** One LoRA a recipe names (#691): `path` is what a request's `lora` field
 *  says, `trigger` what its prompt has to carry. */
export interface RecipeLora {
  name: string;
  repo: string;
  /** One of the two: a LoRA is a file, or a file per transformer of the model. */
  file?: string;
  files?: Record<string, string>;
  /** The engines it is offered on; absent is every engine of the recipe. */
  engines?: string[];
  trigger: string;
  scale: number;
  path: string;
  /** On a plan and a run: how a client makes this engine use it. `request`
   * is fields for the body of the request it is for; `call` a POST to the
   * run's port that holds until the next one, and `off` the POST that ends it. */
  use?: {
    request?: Record<string, unknown>;
    call?: { path: string; body: Record<string, unknown> };
    off?: { path: string; body: Record<string, unknown> };
  };
}

export interface RecipeSummary {
  id: string;
  name: string;
  model: string;
  container: string;
  description: string;
  solo_only: boolean;
  cluster_only: boolean;
  min_nodes?: number | null;
  mods: string[];
  defaults: Record<string, unknown>;
  is_customized: boolean;
  /** "1" (upstream format) or "2" (structured, multi-engine). */
  recipe_version: string;
  /** Preferred engine, or null when the recipe does not name one. */
  engine: string | null;
  /** The variant the recipe pins (`engine: sglang/inkling-2-mini`), if any. */
  variant?: string | null;
  /** Engine names this recipe can run on. v1 recipes are vLLM-only. */
  engines: string[];
  /** Engine-neutral parameters. Mirrors `defaults` for v1 recipes. */
  params: Record<string, unknown>;
  /** Where the recipe came from: bundled, custom or oci — or "unknown" for an
   *  id none of the three claims, which the card shows no badge for. */
  source: string;
  /** Whether each known engine can run this recipe, and why not when it cannot. */
  engine_support: RecipeEngineSupport[];
  /** What a run downloads, in bytes: the model's weight files as its engine
   *  narrows them, plus a draft model and a vision projector the arguments
   *  name. Null until the hub's file list has been read for every part. */
  download_bytes?: number | null;
  download_parts?: RecipeDownloadPart[];
  /** What the recipe serves: chat, embedding, image, video, speech, transcription, music or decision. Absent
   *  from an older backend, which means chat. */
  serves?: string;
  /** Whether it runs on this fleet (#172). Absent from an older backend,
   *  which the page reads as runs. */
  fit?: RecipeFit;
}

/** The backend's verdict on whether a recipe runs on the nodes this control
 *  plane has: an image for their platform, enough of them, and room in their
 *  memory. `unknown` is a node that has not said what it is — never treated
 *  as a mismatch. `tight` runs, within 10% of a node's memory. */
export interface RecipeFit {
  verdict: "runs" | "unknown" | "wont_run" | "tight";
  /** Why it does not run, when it does not; the first thing to fix. */
  reason: string;
  /** Engine → the variants that run here. */
  engines: Record<string, string[]>;
}

/** Whether the backend said this recipe will not run here. */
export function wontRunHere(r: Pick<RecipeSummary, "fit">): boolean {
  return r.fit?.verdict === "wont_run";
}

/** Why a recipe that runs here is a tight fit, when it is one. */
export function tightHere(r: Pick<RecipeSummary, "fit">): string | undefined {
  return r.fit?.verdict === "tight" ? r.fit.reason : undefined;
}

/** One engine's verdict on a recipe, as the backend's engine plugin reports it. */
export interface RecipeEngineSupport {
  engine: string;
  supported: boolean;
  /** Empty when supported; otherwise the plan-time refusal, verbatim. */
  reason: string;
  enabled: boolean;
}

/** Per-engine overrides from a v2 recipe, kept whole after flattening. */
export interface RecipeEngineSpec {
  image: string | null;
  mods: string[];
  env: Record<string, string>;
  args: string;
  command: string | null;
}

export interface RecipeDetail extends RecipeSummary {
  /** The LoRAs a run of it can apply; absent for a recipe that names none. */
  loras?: RecipeLora[];
  command: string;
  env: Record<string, string>;
  build_args: string[];
  engine_specs: Record<string, RecipeEngineSpec>;
}

/** One rank of a deployment: where it runs and which container it is.
 *
 * Not to be confused with DeployPlan.ranks, which is the *rendered launch*
 * per rank. This is the running gang — the shape the Jobs page expands into
 * one line per rank.
 */
export interface DeploymentRank {
  rank: number;
  /** Address of the node it runs on. Empty means the control node. */
  node: string;
  host: string;
  container_name: string;
  is_head: boolean;
  /** Live container state; present on the single-deployment endpoint only. */
  container?: ContainerStatus;
}

/** A rank we asked to stop and could not confirm gone.
 *
 * Its node's ports stay held until something confirms the container is
 * removed: releasing on inference is where every orphan bug in this class
 * comes from.
 */
export interface DeploymentOrphan {
  rank: number;
  node: string;
  container_name: string;
  reason: string;
  since: string;
}

export interface ContainerStatus {
  status: string;
  running: boolean;
  id: string | null;
  state: Record<string, unknown>;
  error?: string | null;
}

/** A run's one state (#205); `tools/run_state.py` is where it is decided. */
export type RunPhase =
  | "queued"
  | "pulling"
  | "starting"
  | "running"
  | "stopping"
  | "stopped"
  | "deleting"
  | "error"
  | "unknown";

export interface Deployment {
  id: string;
  recipe_id: string;
  name: string;
  /** The recipe's LoRAs, made ready in the run's containers; absent for none. */
  loras?: RecipeLora[];
  /** The model name the API answers to, where the engine checks it (vLLM's
   *  `--served-model-name`); empty for one that ignores it (llama.cpp). */
  served_model?: string;
  params: Record<string, unknown>;
  nodes: string[] | null;
  status: string;
  pid: number | null;
  port: number | null;
  created_at: string;
  started_at: string | null;
  /** When readiness was observed: `running` means this is set. */
  ready_at?: string | null;
  /** When the liveness loop last looked at this run; null when it has not yet. */
  liveness_checked_at?: string | null;
  stopped_at: string | null;
  error_message: string | null;
  launch_command?: string;
  /** Convergence, as distinct from `status`.
   *
   * `status` says what the deployment is — running, pulling, stopped. This
   * says whether what was asked for has happened yet: `in_sync`,
   * `in_progress`, `deleting`, or `unknown` when a node could not be asked.
   * Records written before this existed carry nothing and are settled. */
  sync?: string;
  /** Why it is not settled, in the operator's words. */
  sync_reason?: string;
  /** What an in-progress change is (`stop`), so the badge can name it. */
  sync_intent?: string;
  /** The one state a page renders (#205), derived on the server from
   *  `status`, `sync` and `sync_intent`. Absent only from a server older than
   *  the field, and then the pair is read as before. */
  phase?: RunPhase;
  /** Set on a run the server placed: where it went and why. */
  placement?: RunPlacement | null;
  /** False when a node could not be asked: the phase is the last reading. */
  phase_verified?: boolean;
  /** Why it is unverified, why it is changing, or why it failed. */
  phase_reason?: string;
  /** How the run was made: "native" — a container we drive ourselves — which
   *  is the only runtime there is. Absent on a record written before the
   *  field existed. */
  runtime?: string;
  engine?: string;
  variant?: string;
  image_ref?: string;
  model?: string;
  /** What the run was started to serve, kept from its recipe. Chat when
   *  absent; a chat, image or video run can be benchmarked. */
  serves?: string;
  container_name?: string;
  node_count?: number;
  mods?: string[];
  /** What the launch noted and carried on past (a directory docker had to
   *  create as root, a file kept after start). Shown on the run's page. */
  warnings?: string[];
  /** What the run is, as resolved when it was made; `intent_hash` is its hash. */
  intent?: Record<string, unknown>;
  /** What a measurement of this run is filed under: what it is for its memory, wherever it runs. */
  footprint_key?: string;
  ready?: boolean;
  /** Monotonic attempt counter; carried in every container name and label. */
  generation?: number;
  /** One entry per rank. container_name above is rank zero's, as an alias. */
  ranks?: DeploymentRank[];
  /** Ranks that could not be confirmed gone. Empty on a clean teardown. */
  orphans?: DeploymentOrphan[];
  container?: ContainerStatus;
}

// ── Engine metrics ───────────────────────────────────────────────────────────
//
// What the engine's own Prometheus endpoint said, read by the backend into a
// bounded history. Every number here was published by the engine or
// differenced from two of its counters; nothing is a percentile, because
// neither engine publishes one, and nothing is interpolated.

export interface EngineMetricSample {
  /** Epoch **seconds**, stamped by the backend when it scraped. */
  t: number;
  running: number | null;
  waiting: number | null;
  /** KV-cache occupancy as a fraction from 0 to 1, not a percentage. */
  kv_fraction: number | null;
  prompt_tokens_total: number | null;
  generation_tokens_total: number | null;
  preemptions_total: number | null;
  /** Requests finished since the engine started. An image engine publishes
   *  this in place of token counters; absent from an older server. */
  completed_total?: number | null;
  prompt_tokens_per_second: number | null;
  generation_tokens_per_second: number | null;
  preemptions_per_second: number | null;
  /** The engine restarted: its counters went backwards, so the rates across
   *  this interval are null rather than negative, and the chart breaks here. */
  counter_reset: boolean;
  /** On a point that stands for several readings: their low and their peak. */
  low?: EngineMetricSample;
  peak?: EngineMetricSample;
}

export interface EngineMetricsWindow {
  deployment_id: string;
  available: boolean;
  /** Machine-readable reason the window is empty; null when available. */
  reason: string | null;
  /** The sentence to show an operator when `available` is false. */
  detail: string | null;
  sample_interval_seconds: number;
  /** Seconds one sample covers; null when they are the readings themselves. */
  step_seconds: number | null;
  samples: EngineMetricSample[];
}

export interface NodeSignalSample {
  t: number;
  psi_some_avg10: number | null;
  psi_some_avg60: number | null;
  psi_full_avg10: number | null;
  psi_full_avg60: number | null;
  reclaim_stalls_per_minute: number | null;
  compact_stalls_per_minute: number | null;
  compact_fails_per_minute: number | null;
  oom_kills_per_minute: number | null;
  major_faults_per_second: number | null;
  swap_in_per_second: number | null;
  swap_out_per_second: number | null;
  oom_kills_total: number | null;
  /** Milliseconds in direct reclaim / compaction over the last minute, from the helper's probe; null when it is not attached. */
  reclaim_stall_ms_per_min?: number | null;
  compaction_stall_ms_per_min?: number | null;
  /** A counter went backwards (a reboot): the rates across it are null. */
  counter_reset: boolean;
  /** More than three intervals since the previous reading: no rates across it. */
  gap?: boolean;
  /** On a point that stands for several readings: their low and their peak. */
  low?: NodeSignalSample;
  peak?: NodeSignalSample;
}

/** A node's memory-pressure window, in the engine metrics' triple shape. */
/** What a node's memory guard said, and how long ago. */
export interface MemoryGuardState {
  /** `null` from an agent too old to have a guard. */
  mode: "off" | "warn" | "stop" | null;
  /** What Settings asks for; differs from `mode` while a node has not taken it. */
  wanted?: "off" | "warn" | "stop";
  state: "starting" | "watching" | "warning" | "off" | "stalled" | "unsupported" | "not_running" | "agent_old";
  reason: string | null;
  /** Whether the guard's own memory is locked so it still runs when memory is gone. */
  locked: boolean;
  /** Warns counted since the last one that was an event, and when the last of any kind was (ms). */
  more_warns?: number;
  last_warn_ms?: number | null;
  /** What the guard had to drop because a ring was full. */
  dropped?: { samples: number; verdicts: number; events: number };
  /** Seconds since the node said it. */
  age_seconds: number;
  /** The node cannot be asked now: this is the last thing it said. */
  last_known: boolean;
}

export interface NodeSignalsWindow {
  node_id: string;
  available: boolean;
  reason: string | null;
  detail: string | null;
  sample_interval_seconds: number;
  /** Seconds one sample covers; null when they are the readings themselves. */
  step_seconds: number | null;
  /** Epoch seconds when this window began; it moves when the control plane restarts. */
  started_at: number;
  /** The helper's stall probe, which has its own availability. */
  stalls?: {
    available: boolean;
    reason: string | null;
    /** Why compaction is not measured though reclaim is; null when it is. */
    compaction?: string | null;
    /** Set when the probe is attached but struggling. */
    degraded?: string | null;
  };
  /** The node's memory guard; `null` for a node not asked yet. */
  memory_guard?: MemoryGuardState | null;
  series: NodeSignalSample[];
}

/** One GPU at one instant. A figure the device does not report is null. */
export interface GpuUsage {
  uuid: string;
  utilization: number | null;
  temperature: number | null;
  power: number | null;
  /** Megabytes, for a card with memory of its own only. */
  memory_used: number | null;
  memory_total: number | null;
}

/** One RoCE port with a link: its speed and what it carries, in Gbit/s. */
export interface FabricTraffic {
  hca: string;
  netdev: string;
  speed: number | null;
  tx: number | null;
  rx: number | null;
}

/** One node at one instant (epoch seconds); its memory in megabytes. */
export interface UsageReading {
  t: number;
  memory_used: number | null;
  memory_total: number | null;
  /** CPU use since the reading before, in percent: all cores, and the busiest. */
  cpu?: number | null;
  cpu_busiest_core?: number | null;
  /** The hottest sensor of the node in °C. */
  hottest_sensor?: number | null;
  gpus: GpuUsage[];
  /** Null from an agent that does not read the ports' counters. */
  fabric?: FabricTraffic[] | null;
  /** On a point that stands for several readings: their low and their peak. */
  low?: UsageReading;
  peak?: UsageReading;
}

/** One node's readings, and whether it is being read now. */
export interface NodeUsage {
  id: string;
  available: boolean;
  reason: string | null;
  detail: string | null;
  series: UsageReading[];
}

/** Every node's usage over the window that was asked for. */
export interface UsageHistory {
  /** The control plane's clock when it answered, in epoch seconds. */
  now: number;
  sample_interval_seconds: number;
  /** Seconds one reading covers; null when they are the readings themselves. */
  step_seconds: number | null;
  started_at: number;
  nodes: NodeUsage[];
}

/** One thing a node's host reported, or a marker that some were missed. */
export interface NodeEvent {
  id: number;
  node_id: string;
  boot_epoch: number;
  seq: number | null;
  /** The reporter's short stable identifier: `gpu.xid`, `mem.oom_kill`… */
  kind: string;
  source: string;
  severity: number;
  pid: number;
  comm: string;
  container_id: string;
  /** The run that container belongs to, when this control plane started it. */
  run_id: string;
  detail: Record<string, string>;
  time_unix_ms: number;
  timestamp: string;
  /** Events were missed here. */
  gap: boolean;
}

/** A node's stored events. `reachable: false` is a node that could not be
 *  asked, which is not the same as having nothing to report. */
export interface NodeEventsWindow {
  node_id: string;
  events: NodeEvent[];
  /** How many are stored, or how many of them match the search. */
  total: number;
  /** How many of those are newer than this page. */
  offset: number;
  limit: number;
  /** The oldest id the server still holds. */
  oldest_id: number | null;
  /** Send as `before_id` for the next (older) page; `null` on the last. */
  next_before_id: number | null;
  /** `null` until the control plane has asked once. */
  reachable: boolean | null;
  reason: string | null;
  detail: string | null;
  /** Whether each source that can say is watching (#317): the GPU sensor's
   *  Xid watcher is `sensor`. `available: null` is not known yet. Absent from
   *  a server older than the field. */
  sources?: NodeEventSource[];
}

export interface NodeEventSource {
  source: string;
  available: boolean | null;
  /** The agent's own words; `null` while watching. */
  reason: string | null;
}

export interface GPUStats {
  index: number;
  gpu: string;
  uuid: string;
  name: string;
  memory_total: number;
  memory_used: number;
  memory_free: number;
  memory_supported: boolean;
  temperature: number | null;
  utilization: number | null;
  power_draw: number | null;
  power_limit: number | null;
  /** What only the NVML sensor reads. Each is `null` where the device does not
   *  support it or nvidia-smi answered instead — never a zero — and absent
   *  from a server older than the fields. Clocks in MHz. */
  graphics_clock_mhz?: number | null;
  graphics_clock_max_mhz?: number | null;
  sm_clock_mhz?: number | null;
  sm_clock_max_mhz?: number | null;
  video_clock_mhz?: number | null;
  video_clock_max_mhz?: number | null;
  mem_clock_mhz?: number | null;
  mem_clock_max_mhz?: number | null;
  /** `P0` to `P15`. */
  performance_state?: string | null;
  /** `null`: not measured. `[]`: measured, none active. Includes `idle`. */
  throttle_reasons?: string[] | null;
  /** The reasons that are faults, by kind; `idle` is never one. */
  throttle_faults?: GpuThrottleFault[] | null;
  ecc_corrected?: number | null;
  ecc_uncorrected?: number | null;
  /** Cumulative since the driver loaded. */
  energy_millijoules?: number | null;
  pcie_gen?: number | null;
  pcie_width?: number | null;
  driver_version?: string | null;
  cuda_driver_version?: string | null;
  /** A Mac's: the MB Metal recommends one process keeps resident, and the
   *  `iogpu.wired_limit_mb` that raises it (0: macOS decides). */
  working_set?: number | null;
  /** How much the GPU holds now, in MB; `null` when it was not read. */
  working_set_used?: number | null;
  wired_limit_mb?: number | null;
}

export type GpuThrottleFault = "power_cap" | "thermal" | "power_brake" | "hw_slowdown";

export interface GPUProcess {
  gpu_uuid: string;
  pid: number;
  process_name: string;
  used_memory: number;
  /** Its share of the GPU's time, on a Mac, which reports no memory for it. */
  gpu_percent?: number | null;
  is_tracked?: boolean;
  /** The container the node found it in, when it could tell. */
  container_id?: string;
  /** The deployment that container belongs to, when it is one of ours. */
  deployment?: string;
  container_name?: string;
}

export interface CPUStats {
  total: number;
  used: number;
  free: number;
  available: number;
  usage_percent: number;
}

export interface DiskStats {
  mount: string;
  total: number;
  used: number;
  free: number;
  usage_percent: number;
}

/** One machine's answer.
 *
 * `reachable` is the third state this codebase keeps insisting on: a node that
 * could not be asked has not said it is idle. The row is still here, and it
 * says why — a missing row and a quiet machine look identical on a page. */
export interface NodeStats {
  id: string;
  name: string;
  address: string;
  is_control_plane: boolean;
  reachable: boolean;
  error: string | null;
  /** What the node could not read, in its own words. Empty means nothing. */
  unavailable: string[];
  gpu: GPUStats[];
  /** Which reader answered for `gpu`: the helper's NVML sensor or the
   * `nvidia-smi` fallback. Absent from an older agent. */
  gpu_source?: "nvml" | "nvidia-smi" | "iokit" | "none" | null;
  /** Why the sensor did not answer when `nvidia-smi` did. Not a warning. */
  gpu_source_detail?: string | null;
  /** Host memory. Null when the node did not report it (unreachable, or not read). */
  cpu: CPUStats | null;
  /** Logical cores. Null when the node did not say; never 0. */
  cpu_count?: number | null;
  /** The one-minute load average; null when the node did not say. */
  load_average_1m?: number | null;
  /** How busy the CPUs were since the last reading, in percent: all the cores
   *  together, and the busiest one. Null when unknown (the first reading, an
   *  agent older than the fields); never 0 for "unknown". */
  cpu_percent?: number | null;
  cpu_busiest_core_percent?: number | null;
  /** The hottest sensor the node publishes, which can be well above the GPU's
   *  own reading. Null when it publishes none or none is plausible. */
  hottest_sensor?: { celsius: number; name: string | null } | null;
  disk: DiskStats[];
  processes: GPUProcess[];
  /** How the free memory is cut up (`/proc/buddyinfo`); absent from an older
   *  server or agent, `null` when the node did not report it. */
  memory_shape?: MemoryShape | null;
  /** A Mac's own account of its memory; `null` on every other node. */
  mac_pressure?: MacPressure | null;
  /** A Mac only: it reports no temperature. */
  thermal_state?: ThermalState | null;
  /** What the node's memory guard last said; `null` for a node not asked yet. */
  memory_guard?: MemoryGuardState | null;
}

export type ThermalState = "nominal" | "fair" | "serious" | "critical";

/** Sizes in MB. */
export interface MacPressure {
  level: "normal" | "warning" | "critical" | "unknown";
  available_percent: number | null;
  wired: number;
  compressed: number;
  swap_used: number | null;
}

/** The buddy allocator's free memory, and how much of it a GPU can map with
 *  large pages. `free_bytes` excludes the page cache that `MemAvailable` counts. */
export interface MemoryShape {
  page_size_bytes: number;
  free_bytes: number;
  contiguous_bytes: number;
  contiguous_percent: number;
  largest_block_bytes: number;
  fragmented: boolean;
  blocks: { block_bytes: number; count: number; bytes: number }[];
}

export interface MemoryResponse {
  /** Every registered node, control plane first. */
  nodes: NodeStats[];
}

export interface CacheEntry {
  name: string;
  /** The path as *that node* resolved it — `~` is expanded on the machine. */
  path: string;
  size_bytes: number;
  file_count: number;
  description: string;
  /** False when the directory was never created. Not the same as empty. */
  exists: boolean;
  /** The node's walk stopped at its ceiling, so the size is a floor. */
  truncated: boolean;
  /** Why this one directory could not be measured, when it could not. */
  error: string | null;
}

/** One node's caches, or why it could not be asked.
 *
 * `reachable: false` keeps the section and carries the reason: a node that did
 * not answer has not told us it holds nothing, and a page that drops it reads
 * as a cluster with one fewer machine. */
export interface CacheNode {
  node_id: string;
  name: string;
  address: string;
  is_control_plane: boolean;
  reachable: boolean;
  reason: string | null;
  total_bytes: number;
  dirs: CacheEntry[];
}

export interface CacheResponse {
  /** Every registered node, control plane first. */
  nodes: CacheNode[];
}

/** What one node's clean freed, per cache it was asked about. */
export interface CacheCleanResult {
  name: string;
  path: string;
  removed: boolean;
  freed_bytes: number;
  error: string | null;
}

export interface CacheCleanResponse {
  node: string;
  reachable: boolean;
  reason: string | null;
  results: CacheCleanResult[];
}

export interface SecretsResponse {
  hf_token: string; // masked, e.g. "••••••••abc1" or "" if not set
}

export interface ModSummary {
  id: string;
  description: string;
  files: { name: string; kind: string }[];
  has_patches: boolean;
}

export interface ModDetail extends ModSummary {
  script: string;
}

export interface RecipeCustomization {
  command?: string;
  defaults?: Record<string, unknown>;
  env?: Record<string, string>;
  build_args?: string[];
  container?: string;
  model?: string;
  mods?: string[];
}

export interface CustomRecipeInfo {
  id: string;
  name: string;
  filename: string;
  filepath: string;
  created_at: number;
}

export interface CustomModInfo {
  id: string;
  name: string;
  description: string;
  filepath: string;
  has_run_sh: boolean;
}

export interface ModFileMap {
  [filepath: string]: string;
}

export interface RecipeFormRef {
  save: () => void;
  cancel: () => void;
}

/** The editable part of the settings, which is also the shape of their defaults. */
export type SettingsDefaults = Partial<Omit<Settings, "env_managed" | "env_fixed" | "defaults" | "environment" | "cluster">>;

/** `GET /api/update` (#643). `update_available` is `null` when it is not known:
 *  the check is off, PyPI could not be asked, or this is a dev build. */
export interface UpdateStatus {
  version: string;
  enabled: boolean;
  latest: string | null;
  update_available: boolean | null;
  release_url: string | null;
  checked_at: string | null;
  detail: string;
}

/** `GET /api/update/upgrade` (#643): whether the control plane can upgrade
 *  itself, why not, what a restart would end, and the last attempt. */
export interface UpgradePlan {
  from: string;
  to: string | null;
  can_upgrade: boolean;
  reasons: string[];
  /** The same upgrade by hand, for the way this install was made. */
  commands: string[];
  busy: { downloads?: number; benchmarks?: number; runs_settling?: number };
  state: { state?: string; error?: string; to?: string };
}

export interface Settings {
  default_port_range_start: number;
  default_port_range_end: number;
  webui_port: number;
  agent_auto_update?: boolean;
  /** Ask PyPI whether a newer release is out (#643). */
  update_check?: boolean;
  /** Let the control plane upgrade itself from the console and the CLI. */
  self_update?: boolean;
  job_retention_days: number;
  benchmarking_enabled: boolean;
  playground_enabled: boolean;
  assistant_enabled: boolean;
  assistant_model: string;
  assistant_approval: string;
  assistant_memory: boolean;
  deploy_ready_timeout_seconds?: number;
  default_engine?: string;
  engine_indexes?: string[];
  engine_index_cache_ttl_seconds?: number;
  engines?: Record<string, { enabled?: boolean }>;
  docker_pull_stall_timeout_seconds?: number;
  /** The `docker:` block: what every deployment's container is built with. */
  docker?: DockerSettings;
  /** The `memory:` block: switches for how free memory is prepared. */
  memory?: MemorySettings;
  /** The `doctor:` block: the health sweep's interval. */
  doctor?: DoctorSettings;
  /** The `models:` block: where a model download runs. */
  models?: { download_on?: string; replicate_via?: string; narrow_after_start?: boolean };
  /** The `image_registry:` block: where the registry runs (`control`, `off`, a node id; empty is the default). */
  image_registry?: { host?: string };
  /** The `mod:` block. */
  mod?: { network_policy?: "allow" | "warn" | "deny" };
  /** Fields the environment owns; the form shows them but cannot write them. */
  env_managed?: string[];
  /** The environment variable that fixes each editable field it is fixing now. */
  env_fixed?: Record<string, string>;
  /** Every editable setting as the install ships it, in the same shape, so a
   *  row can offer "reset to default" without keeping a second copy. */
  defaults?: SettingsDefaults;
  /** How this process is configured. Reported, never written from the UI. */
  environment?: EnvironmentReport;
  /** The cluster this control plane actually has. Derived, never written. */
  cluster?: ClusterReport;
}

/** Whether cluster-only recipes can run: a control plane with a peer
 * enrolled has a cluster. Derived from the registry, never written. */
export interface ClusterReport {
  available: boolean;
  /** Nodes to deploy across, this machine included. */
  node_count: number;
}

/** The `doctor:` block: how often the health sweep runs, in seconds. 0 is off. */
export interface DoctorSettings {
  sweep_interval_seconds?: number;
}

/** The `memory:` block: switches for how free memory is prepared. */
export interface MemorySettings {
  compact_before_launch?: boolean;
  /** Tidy a node another run is on when its memory has no unbroken block. */
  compact_beside_runs?: boolean;
  lazy_nccl_communicators?: boolean;
  /** Wait for (and make) free memory before a run starts. */
  check_before_launch?: boolean;
  /** How long the launch waits for memory, 0 to 3600. */
  launch_wait_seconds?: number;
  /** A single reclaim or compaction stall at least this long (ms) becomes a node event. */
  stall_event_ms?: number;
  /** What each node's memory guard does when memory runs short: `warn` or `off`. */
  guard?: "off" | "warn";
  /** Which node clean-ups the doctor checks. Checking changes nothing. */
  node_tuning?: NodeTuningId[];
}

/** The graphics clock limit a node's helper holds (`GET /nodes/{id}/gpu-clock-limit`). */
export interface GpuClockLimit {
  supported: boolean;
  /** A before-and-after measurement is running on a run that spans this node: the limit is not changed meanwhile. */
  measuring: boolean;
  /** Why it cannot be read: `no_helper`, `helper_down`, `helper_old`, `not_linux`, `no_gpu`, `unreachable`, `failed`. */
  reason: string;
  detail: string;
  /** 0 is none. The limit this app set: one set by hand cannot be seen. */
  limit_mhz: number | null;
  /** The GPU's own maximum; 0 when the driver did not say. */
  max_mhz: number | null;
  /** Null when systemd did not answer: unknown is not "no". */
  persisted: boolean | null;
  /** Applied since the node last started: a limit that is persisted and not active failed at boot. Null when unknown. */
  active: boolean | null;
  min_mhz: number;
  recommended_mhz: number;
}

/** The node clean-ups, in the doctor's catalogue order
 *  (`spark_pulse/agent/node_tuning.py`). */
/** A run a before-and-after measurement can use: serving, chat, on the node. */
export interface TrialRun {
  deployment_id: string;
  name: string;
  recipe_id: string;
  /** The nodes the run spans: the setting is changed on every one. */
  nodes: string[];
  /** From the run's own measured speed. */
  minutes: number;
}

export interface TrialLeg {
  /** W is the warm-up, thrown away. */
  label: "W" | "A" | "B";
  /** Other traffic spoiled it: it is kept, not counted. */
  voided: boolean;
  traffic: "quiet" | "busy" | "unchecked";
  value: number | null;
  benchmark_id: string;
  tokens_per_second: number | null;
  temperature_c: number | null;
  power_w: number | null;
}

/** One figure under A and under B: absent when it was not read. */
export interface TrialMetric {
  a: number;
  b: number;
  change: number;
  percent: number | null;
  /** The noise between legs, and the range the change is in, at the metric's own level. */
  spread: number;
  interval: [number, number];
  measurable: boolean;
  /** The smallest change, in percent of the reading, this trial's noise could have found. */
  detectable_percent: number | null;
}

/** What the legs say. Speed alone decides `call`; temperature and power sit beside it. */
export interface TrialVerdict {
  call: "faster" | "slower" | "none" | "unknown" | "traffic";
  measurable: boolean;
  metrics: { speed?: TrialMetric; temperature?: TrialMetric; power?: TrialMetric };
  /** False when the engine's request counts could not tell whether others used it. */
  traffic_checked: boolean;
  /** The GPU needs longer than the settle to reach its temperature. */
  temperature_indicative: boolean;
}

/** A node setting measured before and after (`/api/trials`). */
export interface SettingTrial {
  id: string;
  status: "running" | "completed" | "cancelled" | "error" | "interrupted";
  setting: string;
  node_id: string;
  deployment_id: string;
  recipe_name: string;
  /** Every node of the run, with the value it had and the one the trial last set. */
  nodes: { node_id: string; name: string; original: number; applied: number | null }[];
  /** The value tried. */
  value: number;
  step: number;
  plan: string[];
  legs: TrialLeg[];
  verdict: TrialVerdict | null;
  message: string;
  restored: boolean;
  /** Nodes still owed their setting back: tried again until it lands. */
  restore_owed: string[];
  /** Why each owed node has not been put back yet, by node id. */
  restore_why: Record<string, string>;
  /** What was left alone, and why. */
  notes: string[];
  kept: boolean;
  /** Set on the person's say-so after a measurement that could not tell. */
  applied_anyway: boolean;
  undone: boolean;
}

export type NodeTuningId =
  | "desktop"
  | "bluetooth"
  | "printing"
  | "snapd"
  | "dgx_dashboard"
  | "fwupd_refresh"
  | "watermark_boost"
  | "swappiness"
  | "splash"
  /** Not a clean-up to choose: a tip the doctor adds beside them. */
  | "display_memory";

export const NODE_TUNING_IDS: NodeTuningId[] = [
  "desktop",
  "bluetooth",
  "printing",
  "snapd",
  "dgx_dashboard",
  "fwupd_refresh",
  "watermark_boost",
  "swappiness",
  "splash",
];

/** The container knobs every deployment inherits.
 *
 * Nullable numbers mean "not set" rather than zero — `memory_limit_gb: null`
 * is no limit, which is not the same as a limit of nothing. */
export interface DockerSettings {
  privileged?: boolean;
  memory_limit_gb?: number | null;
  memory_swap_limit_gb?: number | null;
  shm_size_gb?: number;
  pids_limit?: number;
  nofile_limit?: number;
  cache_dirs?: string[];
  keep_entrypoint?: boolean;
}

/** Configuration an operator needs to see and must not change from a browser.
 *
 * `database_url` arrives with any password already removed — the host and
 * database answer "which database am I on" without putting a credential on a
 * page someone can read over a shoulder. */
export interface EnvironmentReport {
  database_url: string;
  database_backend: string;
  external_url: string;
  cors_allowed_origins: string[];
  auth_enabled: boolean;
  oidc_provider_url: string;
  mcp_enabled: boolean;
  mcp_path: string;
  /** `auto` runs an agent for this machine; `off` is a control-only deployment. */
  control_agent?: "auto" | "off";
  /** The installed version of the control plane. */
  version?: string;
  /** The settings file, with the home directory shortened to `~`. */
  settings_path?: string;
  /** Every value this process's environment fixes, by the variable that does. */
  environment_decides?: Record<string, string>;
  /** How many machines of each kind. `other` is ARM Linux (perhaps a DGX
   *  Spark) or a node that never said; absent from an older server. */
  machines?: MachineCounts;
  /** The control node's own image registry: how a worker node gets an engine
   *  image without every node pulling from the internet. Empty when it could
   *  not be resolved. */
  image_registry?: { available?: boolean; reason?: string; host?: string; host_default?: string; host_warning?: string; mode?: string; address?: string; port?: number; upstream?: string };
}

export interface MachineCounts {
  mac: number;
  pc: number;
  other: number;
}

/** Whether a figure is better higher or lower, as the server declares it. */
export type FigureDirection = "higher" | "lower" | "neutral";

/** One measured figure: its unit, and which way is better. Declared on the
 *  server (`benchmark_figures.METRICS`) and used as sent. */
export interface BenchmarkFigure {
  key: string;
  value: number;
  unit: string;
  direction: FigureDirection;
  group: "speed" | "wait" | "quality" | "node";
  /** For the best total speed: how many users it came at. */
  users?: number;
}

export interface BenchmarkHeadline extends BenchmarkFigure {
  /** The figures that go beside it in a sentence. */
  beside: BenchmarkFigure[];
  /** What it was read at: `users`, `context_tokens`, a picture's `size`. */
  condition: Record<string, unknown>;
}

/** How a benchmark's headline moved from the previous one of the same setup. */
export interface BenchmarkChange {
  previous_id: string;
  previous_at: string;
  key: string;
  group: string;
  percent: number;
  verdict: "better" | "worse" | "same" | "neutral";
}

export interface BenchmarkTestRow {
  users: number;
  context_tokens: number;
  reply_tokens: number | null;
  prefill_tps: number | null;
  total_tps: number | null;
  peak_tps: number | null;
  first_token_seconds: number | null;
}

/** What the server decides about a benchmark, so every reader says the same. */
export interface BenchmarkView {
  kind: string;
  /** Measuring; failed (with `reason`); measured nothing; or measured. */
  state: "measuring" | "failed" | "nothing" | "measured";
  engine: string | null;
  nodes: number | null;
  model: string | null;
  headline: BenchmarkHeadline | null;
  figures: BenchmarkFigure[];
  change: BenchmarkChange | null;
  reason: string | null;
  progress: { done: number; total: number } | null;
  /** Only on one benchmark read alone. */
  settings?: Record<string, unknown>;
  series?: {
    by_users?: { users: number; total_tps: number; per_user_tps: number }[];
    by_context?: { context_tokens: number; first_token_seconds: number }[];
  };
  tests?: BenchmarkTestRow[];
}

export interface BenchmarkResult {
  benchmark_id: string;
  deployment_id: string;
  recipe_id: string;
  recipe_name: string;
  status: "running" | "completed" | "error";
  started_at: string;
  completed_at: string | null;
  params: Record<string, unknown>;
  results: Record<string, unknown> | null;
  view: BenchmarkView;
}

/** The figures of benchmarks of one kind, side by side against a base. */
export interface BenchmarkComparison {
  kind: string;
  base: string;
  run_ids: string[];
  runs: Record<string, BenchmarkResult>;
  groups: {
    group: BenchmarkFigure["group"];
    figures: {
      key: string;
      unit: string;
      direction: FigureDirection;
      group: string;
      values: Record<string, { value: number | null; percent: number | null; verdict: BenchmarkChange["verdict"] | null }>;
    }[];
  }[];
  /** What the runs asked for differently, the engine and node count included. */
  settings_diff: { key: string; values: Record<string, unknown> }[];
}

// ── OCI Registry Types ───────────────────────────────────────────────────────

/** Non-secret auth fields the real backend reports back on a registry.
 *
 * A stored token or password is never echoed here — `routers/oci.py`'s
 * `GET /api/oci/registries` returns them in plaintext today, but the edit
 * dialog deliberately never reads them regardless, so this type does not
 * carry them either. Only `type` and (for username/password auth) the
 * username are safe to pre-fill a form with. */
export interface OciRegistryAuth {
  type: "token" | "username_password" | "none";
  username?: string;
}

export interface OciRegistry {
  name: string;
  url: string;
  enabled: boolean;
  default: boolean;
  auth_type: "token" | "username_password" | "none";
  auth?: OciRegistryAuth;
  connected?: boolean;
  error?: string;
}

/** A new secret going *out* to `PUT /api/oci/registries/{name}`, as opposed
 *  to `OciRegistryAuth`, which is what can safely come back in. `token` and
 *  `password` are write-only — present only when the operator entered a new
 *  one, since the backend merges a partial `auth` update rather than
 *  replacing it (see `update_registry` in `tools/oci_registry.py`). */
export interface OciRegistryAuthUpdate {
  type: "token" | "username_password" | "none";
  username?: string;
  token?: string;
  password?: string;
}

/** Body for `PUT /api/oci/registries/{name}` — only the fields being
 *  changed belong here; omitted fields are left untouched. */
export interface OciRegistryUpdate {
  url?: string;
  enabled?: boolean;
  default?: boolean;
  auth?: OciRegistryAuthUpdate;
}

export interface OciCollection {
  name: string;
  version: string;
  display_version: string;
  description: string;
  vendor: string;
  license: string;
  recipe_count: number;
  digest: string;
  registry: string;
}

/** One recipe in the collection view. `removed` is a recipe installed from
 *  this collection that its newest version no longer ships. */
export type OciRecipeStateName = "not_installed" | "installed" | "update" | "local_edits" | "removed";

export interface OciRecipeState {
  /** What the collection calls it — the display name. */
  name: string;
  /** The id it is, or would be, installed as (`oci-<slug>`). */
  recipe_id: string;
  description: string;
  model: string;
  container: string;
  solo_only: boolean;
  cluster_only: boolean;
  serves?: string;
  state: OciRecipeStateName;
  installed_version: string;
  /** Upstream content differs from what was installed. Separate from `state`
   *  because a locally edited recipe can also be behind. */
  update_available: boolean;
  local_changes: boolean;
}

export interface OciCollectionState {
  collection: string;
  registry: string;
  description: string;
  latest_version: string;
  display_version: string;
  /** The oldest version anything here was installed from; empty when nothing is. */
  installed_version: string;
  /** False when the newest version's files could not be read to compare. */
  checked: boolean;
  recipes: OciRecipeState[];
}

export interface OciCollectionApplyResult {
  collection: string;
  version: string;
  results: {
    recipe: string;
    recipe_id: string;
    success: boolean;
    action?: "installed" | "updated" | "up_to_date" | "skipped_local_edits";
    error?: string;
  }[];
}

export interface OciRecipeMeta {
  name: string;
  source: string;       // registry name
  collection: string;
  version: string;
  digest: string;
  installed_at: string;
  updated_at: string;
  local_changes: boolean;
  /** What the collection calls the recipe. */
  display_name?: string;
  /** Stems the file was on disk under before the slug rule renamed it. */
  previous_names?: string[];
}

export interface OciAutoUpdateSettings {
  enabled: boolean;
  overwrite_local: boolean;
}

// ── Cluster Orchestration Types ──────────────────────────────────────────────

// ── Engines ─────────────────────────────────────────────────────────────────

export interface EngineCapabilities {
  mods?: boolean;
  pr_mods?: boolean;
  solo?: boolean;
  cluster?: boolean;
  mesh?: boolean;
  /** The kinds the engine serves: its spec's claim when it makes one, its
   *  renderer's otherwise. Absent from an older server. */
  serves?: string[];
}

export interface EngineVerification {
  nodes: number;
  model: string;
  date: string;
  tp?: number;
  pp?: number | null;
  notes?: string;
}

export interface EnginePorts {
  api: number;
  rendezvous?: number | null;
  /** The port each worker rank listens on when the engine spans nodes by
   *  serving rather than by forming a rendezvous — llama.cpp's RPC backend. */
  rpc?: number | null;
}

export interface EngineSummary {
  engine: string;
  variant: string;
  key: string;
  description: string;
  image: string;
  image_ref: string;
  version: string;
  tag: string;
  digest: string | null;
  legacy_tags: string[];
  capabilities: EngineCapabilities;
  verified: EngineVerification[];
  ports: EnginePorts;
  readiness: string;
  /** Where the served model id is reported; SGLang's differs from readiness. */
  models_endpoint: string | null;
  metrics: string | null;
  source: string;
  enabled: boolean;
  /** False when no image has been published for this engine: pulling it
   * answers 403 rather than an image. Older payloads omit both fields. */
  available?: boolean;
  /** `available` and `enabled` together — whether a deploy could use it. */
  usable?: boolean;
}

export interface EngineDetail extends EngineSummary {
  runtime: Record<string, unknown>;
  sources: Record<string, unknown>;
  arch: string[];
  gpu_arch: string[];
  /** Builds for nodes that run no container, by platform (`darwin/arm64`). */
  artifacts: Record<string, EngineArtifact>;
}

export interface EngineArtifact {
  kind: "archive";
  url: string;
  sha256: string;
  size: number;
  entry: string;
}

/** One configured engine index, as the registry last saw it. */
export interface EngineIndexStatus {
  ref: string;
  /** Engines it published at its last successful fetch (0: none yet). */
  engines: number;
  /** Epoch seconds of that fetch, or null if it has never succeeded. */
  fetched_at: number | null;
  /** The latest fetch's failure, cleared by the next one that succeeds. */
  error: string | null;
}

export interface EngineListResponse {
  default_engine: string;
  engines: EngineSummary[];
  /** Absent from a server older than the index being the registry. */
  indexes?: EngineIndexStatus[];
  /** The indexes this package ships with. */
  default_indexes?: string[];
  /** True when SPARK_PULSE_ENGINE_INDEXES decides them, not Settings. */
  indexes_env_managed?: boolean;
}

export interface EngineIndexRefreshResult {
  refreshed: boolean;
  reason?: string;
  engines: number;
  indexes: { ref: string; status: string; engines?: number; error?: string }[];
}

export interface RenderNode {
  host: string;
  ip?: string;
  eth_if?: string;
  ib_if?: string;
}

export interface RenderRequest {
  recipe_id: string;
  engine?: string;
  variant?: string;
  model?: string;
  params?: Record<string, unknown>;
  extra_args?: string[];
  nodes?: (RenderNode | string)[];
  solo?: boolean;
}

export interface LaunchScript {
  node_rank: number;
  host: string;
  command: string;
  env: Record<string, string>;
  script: string;
}

// ── Deployment plan (dry run) ────────────────────────────────────────────────

export interface DeployPlanRequest {
  recipe_id: string;
  name?: string;
  engine?: string;
  variant?: string;
  model?: string;
  params?: Record<string, unknown>;
  extra_args?: string[];
  nodes?: string[];
  allow_missing_model?: boolean;
  /** Start although the weights alone are more than a node has. */
  skip_memory_fit?: boolean;
  /** `nodes` is only what the form showed under Automatic: the server decides
   *  again at create, and a node the operator ticked is never sent this way. */
  automatic?: boolean;
  /** The form's explicit ask for this many nodes, because its shape needs them. */
  spread?: number;
}

/** What a tidy of a node's memory found, in blocks of 1 MiB or more. */
export interface MemoryReading {
  /** Zone Normal, where the GPU driver allocates and the warning is judged;
   *  `all_zones` only when the node's reply had no zones. */
  basis: "zone_normal" | "all_zones";
  free_bytes: number;
  unbroken_bytes: number;
  unbroken_percent: number;
  largest_block_bytes: number;
}

/** The answer of `POST /api/nodes/{id}/memory/tidy`. `not_confirmed` is not
 *  `failed`: the helper took the request and did not answer, so the write may
 *  have happened. */
export interface MemoryTidy {
  node_id: string;
  node: string;
  status: "tidied" | "failed" | "not_confirmed";
  did: string;
  via: "helper" | "sudo" | "none" | "unknown";
  detail: string;
  seconds: number;
  before: MemoryReading | null;
  after: MemoryReading | null;
  runs: string[];
}

/** One node as the pre-flight sees a run on it (`node_choice.Candidate`). */
export interface PlacementCandidate {
  id: string;
  label: string;
  address: string;
  is_control: boolean;
  readable: boolean;
  fits: boolean;
  /** The model and the image are already there. */
  ready: boolean;
  /** Free memory in pieces too small for the GPU driver: an engine may not start. */
  broken_memory: boolean;
  /** Null when the node could not be asked: unknown, never zero. */
  free_bytes: number | null;
  left_bytes: number | null;
  why_not: string;
  holders: string[];
  /** False when what stops it is memory (the other reasons are run-wide or the node's own). */
  memory_ok: boolean;
  /** What this run claims on the node (bytes); null when it claims none. */
  claim_bytes: number | null;
  /** Where the claim came from: `fraction`, `recipe` or `observed` (a measurement). */
  claim_source: string;
  /** The node's total memory (bytes); null when it was not read. */
  total_bytes: number | null;
  /** The room the node had before this run's claim (bytes); null when unknown. */
  room_bytes: number | null;
}

/** What a run's record keeps of how its node was chosen. */
export interface RunPlacement {
  automatic: boolean;
  /** The node names, not addresses. */
  nodes: string[];
  reason: string;
  warnings: string[];
}

/** Where a run that names no node goes, and why (`resolve_placement`). */
export interface Placement {
  automatic: boolean;
  /** Set when the run's own shape spans several nodes and the server spread it. */
  spread?: boolean;
  /** What to send: a lone control node is its own address. */
  nodes: string[];
  labels: string[];
  /** The server's own one-line account, in English. */
  reason: string;
  warnings: string[];
  candidates: PlacementCandidate[];
  /** Epoch seconds of the choice; present on a run the server placed. */
  resolved_at?: number;
}

/** How the HF cache reaches a pod in the Kubernetes preview (#164). */
export type KubernetesHfCache = "pvc" | "hostPath";

export interface KubernetesPlanRequest extends DeployPlanRequest {
  hf_cache?: KubernetesHfCache;
}

/** What the run's intent could not tell the manifests (#164). */
export interface KubernetesFinding {
  code: string;
  detail: string;
}

/** A run rendered as Kubernetes manifests. Never applied. */
export interface KubernetesPlan {
  backend: "kubernetes";
  deployment_id: string;
  recipe_id: string;
  engine: string;
  variant: string;
  image: string;
  namespace: string;
  port: number;
  intent_hash: string;
  manifests: Record<string, unknown>[];
  yaml: string;
  findings: KubernetesFinding[];
  warnings: string[];
  applied: false;
}

export interface DeployContainerSpec {
  image: string;
  name: string;
  command: string;
  env: Record<string, string>;
  labels: Record<string, string>;
  mounts: Record<string, string>;
  privileged: boolean;
  ipc_host: boolean;
  network_host: boolean;
  shm_size_gb: number;
  devices: string[];
  cap_add: string[];
  ulimits: Record<string, string>;
  memory_limit_gb: number | null;
  pids_limit: number;
  nofile_limit: number;
  port_mappings: string[];
  entrypoint_clear: boolean;
}

export interface DeployRankPlan {
  rank: number;
  /** The address the rank runs on; empty for this machine. */
  node: string;
  host: string;
  container: DeployContainerSpec;
  command: string;
  script: string;
  is_head: boolean;
  /** For an RPC head: one entry per worker. Empty everywhere else. */
  rpc_endpoints: Record<string, unknown>[];
  model_source: string;
  model_path: string;
}

export interface DeployPlan {
  /** Set when the run named no node and the control plane chose one. */
  placement?: Placement | null;
  /** What a measurement of this run is filed under; the same wherever it is planned. */
  footprint_key?: string;
  deployment_id: string;
  recipe_id: string;
  recipe_name: string;
  name: string;
  engine: string;
  variant: string;
  image_ref: string;
  model: string;
  solo: boolean;
  nodes: string[];
  node_count: number;
  port: number;
  rendezvous_port: number | null;
  readiness_path: string;
  readiness_url: string;
  metrics_path: string | null;
  mods: string[];
  /** The recipe's LoRAs the run will have ready; empty for none. */
  loras: RecipeLora[];
  params: Record<string, unknown>;
  extra_args: string[];
  launch_command: string;
  ranks: LaunchScript[];
  /** One entry per rank, with the container each gets and the model file it loads. */
  rank_plans: DeployRankPlan[];
  /** The repositories the recipe names beside the model. */
  downloads: Record<string, unknown>[];
  container: DeployContainerSpec;
  cache_mounts: string[];
  /** Whether the image is already on this host, from the plan's own check. */
  image_present: boolean;
  /** Size of the local copy when there is one; null when it must be pulled. */
  image_size_bytes: number | null;
  /** Whether the model is in the local catalogue. A plan permits a missing
   *  model — this is how the preview can say so before the deploy refuses. */
  model_present: boolean;
  /** Where the bytes the engine loads come from — `hf-cache` when the control
   *  plane resolved a file inside the mounted cache, `engine-download` when
   *  the engine will fetch its own copy. Empty for every engine that is handed
   *  a model id, because that is nobody's choice to report. */
  model_source: "" | "hf-cache" | "engine-download";
  /** The resolved file, as the container sees it. Set only with `hf-cache`. */
  model_path: string;
  /** The model readiness has to name, where readiness is the model listing
   *  (vLLM's `/v1/models`); empty for an engine ready on `/health`. */
  served_model?: string;
  /** The fraction of each node's memory this run claims; null for an engine
   *  that takes none (llama.cpp allocates as it goes). */
  gpu_memory_utilization?: number | null;
  /** Whether memory will be compacted on each idle node before launch. */
  compact_before_launch?: boolean;
  /** One entry per node the run occupies: who else is on it and what is left. */
  memory_budget?: MemoryBudget[];
  /** What the run will serve; the record keeps the same value. */
  serves?: string;
  warnings: string[];
  runtime: string;
  created_at: string;
}

/** Another run's claim on a node. `bytes` null is unknown, never zero. */
export interface MemoryHolder {
  id: string;
  name: string;
  fraction: number | null;
  bytes: number | null;
  /** `observed`: the largest a run of the same intent was seen holding. */
  source: "fraction" | "measured" | "observed" | "unknown";
  /** What the node's containers were measured holding, when read. */
  measured_bytes?: number | null;
  /** The largest this intent was seen holding on an earlier run. */
  observed_bytes?: number | null;
  reason: string;
}

/** A node's memory beside the runs already on it (`tools/memory_budget.py`). */
export interface MemoryBudget {
  node: string;
  key: string;
  label: string;
  total_bytes: number | null;
  reserve_bytes: number;
  holders: MemoryHolder[];
  held_bytes: number;
  left_bytes: number | null;
  /** The largest fraction that still fits, rounded down to 0.01. */
  max_fraction: number | null;
  claim_fraction: number | null;
  claim_bytes: number | null;
  /** Where the claim came from; empty when there is none. */
  /** `recipe`: what the recipe says a run on its engine takes (`memory_gib`). */
  claim_source?: "fraction" | "observed" | "recipe" | "";
  /** Memory in use on a unified node that no run accounts for. */
  unattributed_bytes?: number | null;
  fits: boolean | null;
  complete: boolean;
  reason: string;
  unknown: string[];
}

// ── Pre-flight ──────────────────────────────────────────────────────────────

/** `pass` | `warn` | `fail`. Warn is a first-class answer, not a soft fail. */
export type PreflightStatus = "pass" | "warn" | "fail";

/** `blocked` cannot proceed; `slow` will work but has bytes to move first. */
export type PreflightVerdict = "ready" | "slow" | "blocked";

/** One check on one node: what it is, what was seen, and what to do. */
export interface PreflightCheck {
  id: string;
  title: string;
  /** The node it ran on, by the name the operator gave it. */
  node: string;
  node_id: string;
  status: PreflightStatus;
  observed: string;
  /** What to do about it. Filled on every non-passing check. */
  remedy: string;
  /** Bytes that must transfer, when that is knowable. */
  delay_bytes: number;
  /** Whether this warning costs time even when the size is unknown. */
  costs_time: boolean;
  detail: Record<string, unknown>;
}

export interface PreflightNode {
  id: string;
  label: string;
  address: string;
  is_control_plane: boolean;
  ranks: number[];
}

export interface PreflightReport {
  verdict: PreflightVerdict;
  summary: string;
  can_proceed: boolean;
  delays: boolean;
  estimated_transfer_bytes: number;
  counts: { pass: number; warn: number; fail: number };
  nodes: PreflightNode[];
  checks: PreflightCheck[];
  /** Checks that failed: the deployment cannot start until they are fixed. */
  blocking: PreflightCheck[];
  /** Warnings that cost time — a pull, a replication. */
  delaying: PreflightCheck[];
  /** Warnings that cost nothing but are worth reading. */
  advisories: PreflightCheck[];
  plan: {
    recipe_id: string;
    engine: string;
    variant: string;
    image_ref: string;
    model: string;
    port: number | null;
    rendezvous_port: number | null;
    node_count: number;
  };
  checked_at: string;
}

export interface RenderResult {
  recipe_id: string;
  engine: string;
  variant: string;
  image_ref: string;
  model: string;
  solo: boolean;
  nodes: string[];
  readiness: string;
  metrics: string | null;
  ports: EnginePorts;
  cache_mounts: string[];
  container: Record<string, unknown>;
  ranks: LaunchScript[];
}

// ── Models ───────────────────────────────────────────────────────────────────

export interface ModelSource {
  name: string;
  type: "hf_hub" | "local_path";
  endpoint?: string;
  token_secret?: string;
  path?: string;
}

export interface ModelConfigSummary {
  architectures: string[];
  model_type: string | null;
  torch_dtype: string | null;
  quantization: string[];
  quantization_method: string | null;
}

export interface ModelRevision {
  revision: string;
  path: string;
  size_bytes: number;
  last_modified: string | null;
  refs: string[];
  config: ModelConfigSummary | null;
}

export interface ModelEntry {
  id: string;
  source: string;
  source_type: "hf_cache" | "local_path";
  path: string;
  repo_path?: string;
  revision: string | null;
  revisions: ModelRevision[];
  size_bytes: number;
  last_modified: string | null;
  config: ModelConfigSummary | null;
  /** The GGUF files in the snapshot and the quantisation each one's name
   *  declares. A GGUF repo has no config.json; this is its precision. */
  gguf?: GgufFile[];
  /** What it serves: a recipe that uses it says so, or its own files do. Null
   *  when neither does. */
  serves?: string | null;
  referenced_by: string[];
}

export interface GgufFile {
  file: string;
  /** `q8_0`, `q4_k_m`, `f16`… or empty when the name says none. */
  quant: string;
  size_bytes: number;
}

export type DownloadStatus = "queued" | "running" | "completed" | "failed" | "cancelled";

export interface ModelDownloadJob {
  id: string;
  model: string;
  source: string;
  endpoint?: string | null;
  revision: string | null;
  allow_patterns: string[] | null;
  status: DownloadStatus;
  bytes_done: number;
  bytes_total: number;
  current_file: string | null;
  path: string | null;
  error: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface ModelSyncNodeResult {
  node: string;
  ok: boolean;
  error: string | null;
  duration_s: number;
  /** True when the node already held a verified copy and nothing transferred. */
  skipped?: boolean;
  /** Why: "node already holds a verified copy of this revision", a transfer
   *  failure, etc. Present whether or not the node succeeded. */
  reason?: string;
}

export interface ModelSyncResult {
  model: string;
  path: string;
  ok: boolean;
  results: ModelSyncNodeResult[];
}

export interface ModelPresence {
  model: string;
  local: boolean;
  /** The three-state verdict for this machine — absent, partial, verified —
   *  where `local` is only its "verified" case. A partial copy here is a real
   *  answer, and a boolean has nowhere to put it. */
  local_state?: string;
  /** An `allow_patterns` download fetched a deliberate subset, so the files it
   *  skipped are not missing — they were never asked for. */
  local_filtered?: boolean;
  nodes: {
    node: string;
    present: boolean;
    state?: string;
    filtered?: boolean;
    error: string | null;
  }[];
}

export interface ModelDeleteResult {
  deleted: string;
  path: string;
  freed_bytes: number;
  /** One row per node asked: the control node first, then those named. */
  nodes?: {
    node: string;
    removed: boolean;
    freed_bytes: number;
    /** A linked model: only the link went, and this is where its data stays. */
    left_behind?: string;
    error: string | null;
  }[];
}

// ── Engine images ──────────────────────────────────────────────────

export interface ImageEntry {
  ref: string;
  repository: string;
  tag: string;
  tagged_ref: string;
  engine: string;
  variant: string;
  engine_key: string;
  version: string;
  legacy_tags: string[];
  source: string;
  description: string;
  present: boolean;
  image_id: string;
  size_bytes: number;
  created: string | null;
  /** Digest of the copy on this host, from the image's RepoDigests. */
  local_digest: string;
  /** Digest the engine index advertises for this version, when it has one. */
  index_digest: string;
  /** The index advertises a digest the local tag no longer resolves to. */
  digest_drift: boolean;
  update_available: boolean;
}

export type ImagePullStatus = "queued" | "running" | "completed" | "failed" | "cancelled";

export interface ImagePullJob {
  id: string;
  ref: string;
  repository: string;
  tag: string;
  status: ImagePullStatus;
  bytes_done: number;
  bytes_total: number;
  percent: number;
  layers: number;
  current_status: string | null;
  image_id: string | null;
  error: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface ImageSyncNodeResult {
  node: string;
  ok: boolean;
  skipped: boolean;
  error: string | null;
  duration_s: number;
}

export interface ImageSyncResult {
  ref: string;
  image_id: string;
  ok: boolean;
  results: ImageSyncNodeResult[];
}

export interface ImagePresence {
  ref: string;
  local: boolean;
  image_id: string;
  nodes: { node: string; present: boolean; image_id: string; matches: boolean; error: string | null }[];
}

export interface ImageNodeRemoval {
  node: string;
  removed: boolean;
  /** The references actually removed there — a node holds what it pulled, not
   *  necessarily the name this host uses. */
  refs?: string[];
  error: string | null;
}

export interface ImageDeleteResult {
  deleted: string;
  image_id: string;
  freed_bytes: number;
  /** Present only when nodes were named in the request. */
  nodes?: ImageNodeRemoval[];
}

// ── Node registry ────────────────────────────────────────────────────────────

/** The three states the plan insists are shown as three states.
 *
 * `unknown` is the one that matters: a node we cannot reach while its rank is
 * still serving is unverified, not failed.
 */
export type NodeState = "healthy" | "unknown" | "dead" | "awaiting_approval";

/** Whether a node reaches the Hugging Face Hub and the image registries, as its
 * agent last reported. `unknown` is an older agent or a node never asked. */
export type Reach = "reachable" | "unreachable" | "unknown";
export interface NodeOutbound {
  huggingface: Reach;
  /** One entry per Hub endpoint checked. */
  hubs?: { host: string; state: Reach; detail?: string }[];
  registries: { host: string; state: Reach; detail?: string }[];
  checked_unix: number;
  /** A proxy from the agent's environment carried at least one request. */
  via_proxy?: boolean;
}

/** One machine the control plane knows about.
 *
 * `id` is minted by the server and is not derived from the name, the address
 * or `/etc/machine-id` — DGX Sparks ship with duplicate machine-ids. Renaming
 * or re-addressing a node does not move its identity.
 */
export interface ClusterNode {
  /** Absent from a control plane older than the field. */
  outbound?: NodeOutbound;
  id: string;
  name: string;
  address: string;
  is_control_plane: boolean;
  /** Whether new runs may be placed on it. Absent from a control plane older
   * than the field, which means true. */
  schedulable?: boolean;
  ssh_user: string;
  ssh_key_path: string;
  ethernet_interface: string;
  infiniband_interfaces: string[];
  /** Addresses on the ConnectX fabric, written by a verified fabric apply.
   * What a bulk transfer prefers over `address`. */
  fabric_addresses?: string[];
  state: NodeState;
  last_seen: string | null;
  machine_id: string;
  /** `linux/arm64`, `darwin/arm64`; empty for a node that never said. */
  platform?: string;
  /** What the agent transport knows: whether this machine has an agent at
   * all, and whether it is on the wire now. Absent when the transport is not
   * running. */
  agent?: NodeAgentState;
  /** The health sweep's verdict: a broken light finding is `broken` here and
   * still a warning on the list, never offline. Absent from an older server. */
  health?: NodeHealthStatus;
  /** `current` | `pending` | `unavailable: <reason>`; absent until a look. */
  helper_update?: string | null;
  /** Whether a `pending` helper is being brought along (false with automatic
   * updates off, when nobody does). */
  helper_updating?: boolean;
  /** With `pending`: the helper units still on an older build. */
  helper_units_behind?: string[];
  /** Present only on a node that enrolled with a join token and waits for an
   * operator to admit or deny it. */
  awaiting?: AwaitingNode;
}

/** What an operator needs to decide on a node waiting at the door. */
export interface AwaitingNode {
  /** The short form of the hardware fingerprint. */
  fingerprint: string;
  facts: {
    hostname?: string;
    platform?: string;
    kernel?: string;
    cpu_count?: number;
    memory_bytes?: number;
    agent_version?: string;
  };
  /** Unix seconds. */
  enrolled_at: number;
}

export interface JoinTokenRequest {
  name: string;
  ttl_seconds: number;
  preapproved: boolean;
  /** Add `--sudoers` to the command, as the SSH onboarding offers. */
  sudoers: boolean;
  /** Add `--helper`: install the privileged helper (needs sudo on the node). */
  helper: boolean;
  /** Start the agent at boot. The command carries `--boot` only to a Mac; a
   *  Linux node ignores the choice, because lingering already starts it. */
  boot: boolean;
}

/** A join token and the command that carries it. The token is in `command`
 * and appears nowhere else in the UI; nothing keeps it. */
export interface JoinToken {
  /** Names the token to revoke it; opens nothing. */
  id: string;
  token: string;
  ca_pin: string;
  /** ISO 8601, UTC. */
  expires_at: string;
  preapproved: boolean;
  name: string;
  command: string;
  bundles: Record<string, string>;
  warning: string | null;
}

/** The result of updating a node's agent over its stream. */
export interface AgentUpdateResult {
  node_id: string;
  name: string;
  updated: boolean;
  version?: string;
  path?: string;
  restarting?: boolean;
  detail?: string;
  /** The agent is too old to update over its stream; reinstall it over SSH. */
  needs_reinstall?: boolean;
}

export interface NodeAgentState {
  enrolled: boolean;
  connected: boolean;
  /** What the node's agent reports itself as. Empty without a connection. */
  version?: string;
  /** Whether it runs the binary this control plane ships, decided from the
   * binary's digest when the agent reports one. `null` without a connection. */
  current?: boolean | null;
  control_plane_version?: string;
  /** `needs a look: ...` when this node's agent rolled back from the release
   * this control plane ships and it is not pushed again; empty otherwise. */
  rolled_back?: string;
  /** On its way to the shipped build: pushed and restarting, or behind with
   * the sweep about to push. False for an outdated agent nobody is moving, or
   * one whose push failed. */
  updating?: boolean;
  /** The container runtime the agent reports. `null` without a connection;
   * an empty `name` is an agent too old to say, or no daemon answering. */
  runtime?: NodeContainerRuntime | null;
}

export interface NodeContainerRuntime {
  name: "" | "docker" | "podman" | string;
  version: string;
  rootless: boolean;
  /** Why the runtime could not be read just now. With an empty `name` the
   *  runtime is unknown, not absent. */
  unknown?: string;
  /** CDI devices the node's spec names (`nvidia.com/gpu=all`). */
  cdi_devices: string[];
}

// ── Diagnosing a node ───────────────────────────────────────────────────────

/** One thing the doctor looked at. `verdict` says who can fix it. */
export interface DoctorFinding {
  check: string;
  status: "ok" | "warn" | "broken" | "unknown";
  detail: string;
  channel: string;
  verdict: "fixable-here" | "needs-a-decision" | "needs-a-human-on-that-machine" | "nothing-to-do";
  remedy: string;
  /** Set only on a node clean-up (`tuning-*`). */
  tuning?: DoctorTuning | null;
  /** Set only on a helper finding: a treat that names `helper` can install it here. */
  install?: boolean;
  /** A typed marker a check sets for a page to key on, never a sentence. For a
   *  known kernel problem: `kernel_fix:kho-off` (a decision is offered),
   *  `kernel_fix_pending:kho-off` (written, waiting for a reboot) or
   *  `kernel_fix_applied:kho-off` (in effect). */
  reading?: string;
  /** The catalogue's group: `agent`, `runtime`, `gpu`, `fabric`, `host`,
   *  `kernel` or `identity`. Empty on a check the catalogue does not hold. */
  category?: string;
  tier?: string;
  /** The sudoers drop-ins the repair of this finding would write. */
  dropins?: string[];
}

/** What one node clean-up reads as on one node. */
export interface DoctorTuning {
  id: NodeTuningId;
  /** The node has what this would turn off. */
  present: boolean;
  /** It is already off. */
  applied: boolean;
  /** Applying it changes what a person at the machine sees or loses. */
  consequential: boolean;
  /** Whether the doctor can apply it from here (a peer with a sudo path). */
  can_treat: boolean;
  /** What the units hold now, when systemd accounts for it. */
  memory_bytes: number | null;
  /** Snaps installed, on the snapd item only. */
  snaps?: string[];
  /** A tip, not a reading: where a setting is, with nothing to read back. */
  tip?: boolean;
  /** What to type on that machine, for a node the doctor cannot treat. */
  apply_commands: string[];
  restore_commands: string[];
}

/** Something the doctor did, or declined to do, and why. */
export interface DoctorRepair {
  check: string;
  action: string;
  applied: boolean;
  detail: string;
  /** How it was carried out: `helper`, `ssh` or `human`; empty for a re-check. */
  via?: "helper" | "ssh" | "human" | "";
  /** It waits on the operator's decision: naming `check` in a treat's
   *  `force` is that decision. Absent from an older control plane. */
  decision?: boolean;
}

/** How a treat would carry out one actionable finding, known before the click. */
export interface DoctorRepairPlan {
  check: string;
  repair: string;
  transport: "helper" | "ssh" | "human";
  needs_ssh: boolean;
  /** An SSH step that needs the operator's sudo password. */
  needs_password: boolean;
  disruptive: boolean;
  /** The line that undoes the repair, or empty when nothing does. */
  reversible: string;
  needs_reboot: boolean;
  /** The line to run on the node, when the transport is `human`. */
  line: string;
  /** Set on a helper clean-up whose SSH fallback would need a sudo password. */
  fallback_needs_password?: boolean;
}

export interface DoctorReport {
  node_id: string;
  host: string;
  channels: string[];
  findings: DoctorFinding[];
  repairs: DoctorRepair[];
  /** Absent from a control plane older than the plan. */
  repairs_plan?: DoctorRepairPlan[];
  /** When the node booted, unix seconds good to a few seconds; null when no
   *  read carried an uptime. */
  booted_at?: number | null;
  healthy: boolean;
}

// ── Installing an agent from the browser ────────────────────────────────────

/** How the installer may log in. `password` pushes the control plane's key
 * and verifies it before anything else; `key` is a private key the operator
 * supplies (unlocked on the control plane, never sent on); `control_plane_key`
 * is for a node whose authorized_keys already holds the control plane's key. */
export type NodeAuthMethod = "password" | "key" | "control_plane_key";

/** The SSH host key a node offers, shown before any secret is sent. */
export interface NodeHostKey {
  host: string;
  port: number;
  algorithm: string;
  fingerprint: string;
}

export interface InstallAgentRequest {
  username: string;
  auth: NodeAuthMethod;
  /** The fingerprint the operator saw and confirmed; the install refuses a
   * node that offers a different one. */
  host_key_fingerprint: string;
  password?: string;
  private_key?: string;
  passphrase?: string;
  sudo_password?: string;
  port?: number;
  scope?: "auto" | "user";
  control_host?: string;
}

/** The helper's own install: the agent install's login, and whether to replace
 *  a helper that is current or newer. */
export interface InstallHelperRequest
  extends Pick<InstallAgentRequest, "username" | "auth" | "host_key_fingerprint" | "password" | "sudo_password" | "port"> {
  force_helper?: boolean;
}

export interface HelperInstallResult {
  status: "installed" | "unchanged" | "skipped" | "failed";
  reason: string;
  /** Why the installer refused, as an id (`downgrade`, …), or empty. */
  refused: string;
  version: string;
  notes: string[];
  concessions: InstallConcession[];
}

/** Something the install went ahead without, and what that costs. */
export interface InstallConcession {
  capability: string;
  detail: string;
  cost: string;
}

/** The installer's account of one install. Nothing secret is in it. */
export interface InstallReport {
  host: string;
  username: string;
  name: string;
  node_id: string;
  scope: string;
  scope_reason: string;
  converged: boolean;
  connected: boolean;
  host_key_fingerprint: string;
  public_key_fingerprint: string;
  key_generated: boolean;
  used_password: boolean;
  capabilities: Record<string, unknown>;
  privileged_calls: { why: string; command: string }[];
  concessions: InstallConcession[];
  steps: string[];
  bundle: Record<string, unknown>;
  unit_path: string;
  identity_dir: string;
  /** The node's registry entry after the install, as `/api/nodes` now shows it. */
  node?: ClusterNode;
}

/** A responder found on the LAN over mDNS. */
export interface DiscoveredPeer {
  address: string;
  port: number;
  service: string;
  hostname: string;
  instance: string;
  node_id: string;
  version: string;
  /** True when it answered `_spark-pulse._tcp` and so identified itself. */
  is_spark_pulse: boolean;
  /** True when this address is already in the registry. */
  registered: boolean;
}

export interface DiscoverNodesResult {
  mdns_available: boolean;
  peers: DiscoveredPeer[];
}

/** The health sweep's last result for one node (`GET /api/nodes/{id}/health`). */
export interface NodeHealth {
  node_id: string;
  findings: DoctorFinding[];
  /** Unix seconds of the last answer; null before the node has ever answered. */
  checked_at: number | string | null;
  stale: boolean;
  /** Why the node could not be asked, when `stale`. */
  reason: string;
  /** False for a node the sweep has not reached yet. */
  swept: boolean;
  /** The sweep is switched off, so what is stored is not current. */
  off?: boolean;
}

/** One row of a node's kept doctor history. */
export interface DoctorHistoryEvent {
  /** Insertion order: what rows are sorted and paged on. */
  seq: number;
  event_id: string;
  node_id: string;
  timestamp: string;
  kind: "diagnose" | "treat" | "repair" | "transition";
  trigger: "manual" | "mcp" | "sweep";
  principal: string;
  check: string;
  status_from: string;
  status_to: string;
  via: "" | "helper" | "ssh" | "human";
  action: string;
  applied: boolean | null;
  detail: string;
  report: Record<string, unknown> | null;
}

/** `GET /api/nodes/{id}/doctor/history`: newest first, with the server's limits. */
export interface DoctorHistoryWindow {
  node_id: string;
  events: DoctorHistoryEvent[];
  total: number;
  limit: number;
  next_before_seq: number | null;
  max_per_node: number;
  retention_days: number;
}

/** The sweep's one word for a node: empty before the first sweep. */
export type NodeHealthStatus = "" | "ok" | "warn" | "broken" | "unknown";

/** One diagnostic: what was seen, and what to do about it — never an error. */
export interface NodeFinding {
  code: string;
  severity: "info" | "warning";
  summary: string;
  remedy: string;
  node_ids: string[];
}

export interface AddNodeRequest {
  name?: string;
  address: string;
  ssh_user?: string;
  ssh_key_path?: string;
  ethernet_interface?: string;
  infiniband_interfaces?: string[];
}

// ── Deployments waiting on a model download ─────────────────────────────────

/** A deployment recorded to run once the model it needs has been downloaded.
 *
 *  Server-side state, not a promise held by the page: a 20 GB download
 *  outlives the tab, and the Models page — where the operator watches the
 *  progress — is not the page the deploy was asked for on. */
export interface ScheduledDeploy {
  id: string;
  /** The model being waited on. */
  model: string;
  /** The download this is behind; several schedules can share one. */
  download_job_id: string;
  status: "waiting" | "deploying" | "done" | "failed" | "cancelled";
  /** What the deployment will be called. */
  name: string;
  recipe_id: string;
  /** The create body, verbatim, to be re-issued when the model lands. */
  request: Record<string, unknown>;
  /** Set once the deployment exists. */
  deployment_id: string;
  error: string;
  created_at: string;
  finished_at: string;
  /** The download job, on the response that created this. */
  download?: ModelDownloadJob;
  /** What the run it started is doing now. `done` means the deployment was
   * created, not that it came up: the pull or the engine can still fail. `null`
   * before a deployment exists and once its record is gone. */
  run?: { id: string; status: string; error: string } | null;
}

// ── The ConnectX fabric ─────────────────────────────────────────────────────

/** One RoCE device and the netdev it drives, as a node's agent reports it. */
export interface FabricPort {
  hca: string;
  netdev: string;
  is_up: boolean;
  cidr: string;
  mtu: number;
}

/** One node's ports as they are now. `reported` is false when no agent has
 * said anything about the machine yet. */
export interface FabricNode {
  node_id: string;
  name: string;
  is_control_plane: boolean;
  reported: boolean;
  mode: string;
  ports: FabricPort[];
  ib_hca: string;
  errors: string[];
  warnings: string[];
  /** Whether the wired 10G port has link; a mesh coordinates over it. */
  wired_management_up?: boolean | null;
  /** What the registry would pin a deploy on this node with, right now. */
  pinned?: { ethernet_interface: string; infiniband_interfaces: string[]; fabric_addresses?: string[]; fabric_mode: string };
}

export interface FabricAssignment {
  netdev: string;
  hca: string;
  cidr: string;
  mtu: number;
  current_cidr: string;
  current_mtu: number;
  changes: boolean;
  peers: { name: string; address: string }[];
}

export type FabricNodeStatus = "configured" | "proposed" | "unknown" | "refused";

/** What one node should hold: the file, and why. */
export interface FabricNodePlan {
  node_id: string;
  name: string;
  status: FabricNodeStatus;
  is_control_plane: boolean;
  assignments: FabricAssignment[];
  reasons: string[];
  netplan: string;
  netplan_path: string;
}

export interface FabricPlan {
  mode: string;
  nodes: FabricNodePlan[];
  problems: string[];
  /** What an operator should know about this shape. Nothing here stops an apply. */
  advice?: string[];
  proposed: string[];
}

export interface FabricResponse {
  transport: boolean;
  nodes: FabricNode[];
  plan: FabricPlan;
}

export interface FabricApplyRequest {
  node_ids?: string[];
  override?: boolean;
  sudo_password?: string;
}

/** One node's apply, as the machine answered it. */
export interface FabricApplyReport {
  node_id: string;
  name: string;
  applied: boolean;
  verified: boolean;
  steps: string[];
  errors: string[];
  readback: Record<string, { cidr: string; address_ok: boolean; mtu: string; mtu_ok: boolean | null }>;
  pings: { netdev: string; peer: string; address: string; reachable: boolean }[];
  privileged_calls: { why: string; command: string; via: string; returncode: number }[];
  /** What was written onto the registry record once the node verified. */
  pinned?: { ethernet_interface: string; infiniband_interfaces: string[]; fabric_addresses?: string[]; fabric_mode: string };
}

export interface FabricApplyResponse {
  mode: string;
  reports: FabricApplyReport[];
  /** Nodes that were already configured and were pinned without a login. */
  pinned?: Record<string, { ethernet_interface: string; infiniband_interfaces: string[]; fabric_addresses?: string[]; fabric_mode: string }>;
}


/** A helper unit's state, as the node's agent reports it. `UNKNOWN` is an
 *  agent too old to ask, or a node that could not be asked: never absent. */
export type HelperUnitState = "RUNNING" | "STOPPED" | "ABSENT" | "INCOMPATIBLE" | "REFUSED" | "UNKNOWN";

export interface HelperUnit {
  unit: "SERVE" | "ACTIONS" | "CACHES";
  state: HelperUnitState;
  version: string;
  binary_sha256: string;
  protocol_version: number;
  capabilities: string[];
  unavailable: { capability: string; reason: string }[];
  detail: string;
  /** How a running unit stands against the helper this control plane ships:
   *  `current`, `out_of_date`, `newer`, `unreported`, or empty. Absent from an older control plane. */
  currency?: "current" | "out_of_date" | "newer" | "unreported" | "";
}

/** `GET /api/nodes/{id}/helper`: each unit on its own. A Mac has only `ACTIONS`. */
export interface NodeHelper {
  units: HelperUnit[];
  /** Why the units read UNKNOWN, when they do. */
  reason: string;
}
