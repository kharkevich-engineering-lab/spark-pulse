//! The container half of the node's Docker surface.
//!
//! Every function here has a counterpart in `spark_pulse/tools/docker.py`, and
//! the contract test drives both against the same scenarios. Where the two
//! could plausibly differ, the reason they must not is written down next to
//! the code rather than left for someone to rediscover.
//!
//! One difference from the Python service is deliberate and is an improvement:
//! nothing here shells out. `DockerService.copy_to_container` runs `docker cp`,
//! which means the *Docker CLI* has to be installed on every node beside the
//! daemon. This agent speaks the Engine API over the socket for everything, so
//! a node needs a daemon and nothing else.

use std::collections::{BTreeMap, HashMap};

use bollard::models::{
    ContainerCreateBody, ContainerSummary, DeviceMapping, DeviceRequest, HostConfig,
    ResourcesUlimits, RestartPolicy, RestartPolicyNameEnum,
};
use bollard::query_parameters::{
    CreateContainerOptionsBuilder, InspectContainerOptions, ListContainersOptionsBuilder,
    LogsOptionsBuilder, RemoveContainerOptionsBuilder, StartContainerOptions,
    StopContainerOptionsBuilder, TopOptions,
};
use bollard::Docker;
use futures_util::StreamExt;

use super::labels;
use super::{DockerResult, OpError};
use crate::proto::{ContainerInfo, ContainerStatus, ExecOutcome, RunContainer, ServeProcessProbe};

/// `OomScoreAdj` of an engine container on a node whose memory guard stops
/// runs. A process may raise its own without a privilege (a rootless runtime
/// accepts it), and 500 is well above what a login session or a service has.
pub const ENGINE_OOM_SCORE_ADJ: i64 = 500;

/// The OOM score a new container gets: [`ENGINE_OOM_SCORE_ADJ`] only for an
/// engine (it belongs to a run) and only when this node's guard is in `stop`
/// mode now. In `warn` or `off` the guard asks nothing of the kernel, and a
/// container made then is the same as one made before the guard existed.
pub fn oom_score_for(label_map: &BTreeMap<String, String>) -> Option<i64> {
    let engine = label_map
        .get(labels::DEPLOYMENT)
        .is_some_and(|d| !d.is_empty());
    let stopping = super::guard::global().is_some_and(|g| g.mode() == super::guard::Mode::Stop);
    (engine && stopping).then_some(ENGINE_OOM_SCORE_ADJ)
}

/// Bytes in a gigabyte, as `DockerService._gb_to_bytes` computes it.
fn gb_to_bytes(gb: f64) -> i64 {
    (gb * 1024.0 * 1024.0 * 1024.0) as i64
}

/// Memory-swap defaults to the limit plus 10 GB, matching
/// `DockerService._calc_memory_swap`. A rank that swaps is a rank that has
/// already lost, but an unset swap limit means *unlimited*, which is worse.
fn memory_swap(memory_limit_gb: f64) -> i64 {
    gb_to_bytes(memory_limit_gb + 10.0)
}

/// What the control plane sends for "whoever the agent on this node runs as".
///
/// Kept byte-for-byte with `docker.AGENT_USER` in the Python service: the two
/// resolve the same sentinel, and the control plane sends one string to both.
pub const AGENT_USER: &str = "agent";

/// Turn a `run_container` user spec into what Docker's `User` field wants.
///
/// The control plane cannot name a peer's uid — nothing in `NodeFacts` carries
/// one — so it sends [`AGENT_USER`] and the resolution happens here, where the
/// answer is simply this process's own identity. The agent runs as the
/// operator whose caches are bind-mounted into the engine, so running the
/// engine as that uid is what keeps the Hugging Face cache theirs instead of
/// leaving root-owned manifests and `.locks/` the control plane cannot use.
///
/// Anything that is not the sentinel is passed through: an operator who wrote
/// `1000:1000`, or a user name the image defines, meant it.
pub(super) fn resolve_user(spec: &str) -> String {
    if spec != AGENT_USER {
        return spec.to_string();
    }
    // SAFETY: `geteuid`/`getegid` cannot fail and touch no memory.
    let (uid, gid) = unsafe { (libc::geteuid(), libc::getegid()) };
    format!("{uid}:{gid}")
}

/// Where a create request goes: Docker's API, or Podman's own (#167).
pub enum CreateVia<'a> {
    Docker,
    /// Podman's `/libpod` API on this unix socket, with the GPU as this CDI
    /// device.
    Libpod {
        socket: &'a std::path::Path,
        gpu: String,
    },
}

/// Create and start a container carrying spark-pulse labels.
///
/// Only the create differs by runtime (see `libpod`); the start, and every
/// operation on the container afterwards, goes through bollard either way.
pub async fn run_container(
    docker: &Docker,
    req: RunContainer,
    via: CreateVia<'_>,
) -> DockerResult<ContainerInfo> {
    let mut metadata = req.metadata.clone().unwrap_or_default();
    let label_map = labels::prepare(&mut metadata, &req.name, &req.image);
    let oom = oom_score_for(&label_map);

    let id = match via {
        CreateVia::Docker => create_with_docker(docker, &req, &label_map, oom).await?,
        CreateVia::Libpod { socket, gpu } => {
            let user = req.user.as_deref().map(resolve_user);
            let spec = super::libpod::create_spec(&req, &label_map, user, &gpu, oom);
            super::libpod::create(socket, &spec).await?
        }
    };

    docker
        .start_container(&req.name, None::<StartContainerOptions>)
        .await
        .map_err(|error| OpError::new("RuntimeError", format!("Docker API error: {error}")))?;

    Ok(ContainerInfo {
        id,
        name: req.name.clone(),
        status: "running".into(),
        image: req.image.clone(),
        metadata: Some(metadata),
        labels: label_map.into_iter().collect(),
    })
}

async fn create_with_docker(
    docker: &Docker,
    req: &RunContainer,
    label_map: &BTreeMap<String, String>,
    oom: Option<i64>,
) -> DockerResult<String> {
    let config = create_config(req, label_map, oom);
    let created = docker
        .create_container(
            Some(
                CreateContainerOptionsBuilder::default()
                    .name(&req.name)
                    .build(),
            ),
            config,
        )
        .await
        .map_err(|error| match error {
            bollard::errors::Error::DockerResponseServerError {
                status_code: 404, ..
            } => OpError::new("RuntimeError", format!("Image not found: {}", req.image)),
            other => OpError::new("RuntimeError", format!("Docker API error: {other}")),
        })?;
    Ok(created.id)
}

/// The create request, as a pure function of what was asked for.
///
/// Separated from the call so it can be tested without a daemon, which
/// matters more here than anywhere else in this file: every field is a
/// decision `DockerService` also makes, and a divergence in any of them — a
/// missing swap limit, a restart policy that is not "no", a lost `IPC_LOCK` —
/// produces a container that *starts* and then behaves differently under
/// load. That is the worst kind of difference to go looking for.
///
/// It also cannot be exercised end to end on a machine without a GPU: every
/// container this builds asks for one, as it must on a Spark. So the shaping
/// is tested here and the daemon interaction is tested separately.
pub fn create_config(
    req: &RunContainer,
    label_map: &BTreeMap<String, String>,
    oom: Option<i64>,
) -> ContainerCreateBody {
    let privileged = req.privileged.unwrap_or(true);
    let shm_size_gb = req.shm_size_gb.unwrap_or(64.0);
    let auto_remove = req.auto_remove.unwrap_or(true);

    // Cache directories mount at the same path inside and out, which is what
    // makes a path in a recipe mean the same thing on either side.
    let mut binds: Vec<String> = req
        .cache_dirs
        .iter()
        .map(|dir| format!("{dir}:{dir}:rw"))
        .collect();
    for (host, container) in &req.mounts {
        binds.push(format!("{host}:{container}:rw"));
    }

    // nofile first and never overridden: the engines open a file descriptor
    // per shard per connection, and the default 1024 is reached long before
    // anything else goes wrong.
    let mut ulimits = vec![ResourcesUlimits {
        name: Some("nofile".into()),
        soft: Some(req.nofile_limit.unwrap_or(1_048_576) as i64),
        hard: Some(req.nofile_limit.unwrap_or(1_048_576) as i64),
    }];
    for (name, raw) in &req.ulimits {
        if name == "nofile" {
            continue;
        }
        let (soft, hard) = raw.split_once(':').unwrap_or((raw.as_str(), raw.as_str()));
        let Ok(soft) = soft.trim().parse::<i64>() else {
            continue;
        };
        let hard = hard.trim().parse::<i64>().unwrap_or(soft);
        ulimits.push(ResourcesUlimits {
            name: Some(name.clone()),
            soft: Some(soft),
            hard: Some(hard),
        });
    }

    // `None` keeps the long-standing behaviour: host networking unless ports
    // are published, because published ports and host networking are mutually
    // exclusive and the rendezvous needs host networking.
    let network_mode = match req.network_host {
        None => req.port_mappings.is_empty().then(|| "host".to_string()),
        Some(true) => Some("host".to_string()),
        Some(false) => None,
    };

    // IPC_LOCK is what lets the engine pin memory for RDMA. A privileged
    // container already has it; an unprivileged one has to be given it, or
    // NCCL silently falls back off the fabric.
    let mut cap_add: Vec<String> = req.cap_add.clone();
    if !privileged && !cap_add.iter().any(|c| c == "IPC_LOCK") {
        cap_add.push("IPC_LOCK".into());
    }

    let host_config = HostConfig {
        binds: (!binds.is_empty()).then_some(binds),
        privileged: Some(privileged),
        pids_limit: req.pids_limit.map(|v| v as i64).or(Some(4096)),
        // Never with host IPC: there the container uses the host's /dev/shm
        // and the size means nothing. Docker ignores it; Podman refuses the
        // whole create (#165), so it is not sent to either.
        shm_size: (!req.ipc_host.unwrap_or(false)).then(|| gb_to_bytes(shm_size_gb)),
        ulimits: Some(ulimits),
        auto_remove: Some(auto_remove),
        // Never restart. A rank is one member of a sharded gang: a rebooting
        // node must not resurrect it into a deployment that was torn down.
        restart_policy: Some(RestartPolicy {
            name: Some(RestartPolicyNameEnum::NO),
            maximum_retry_count: None,
        }),
        device_requests: Some(vec![DeviceRequest {
            count: Some(-1),
            capabilities: Some(vec![vec!["gpu".to_string()]]),
            ..Default::default()
        }]),
        // On a node whose guard stops runs, an engine is the first thing the
        // kernel's OOM killer takes, ahead of the agent, the helper, sshd and
        // everything else on the node. Only a container created now has it:
        // nothing already running is touched.
        oom_score_adj: oom,
        memory: req.memory_limit_gb.filter(|gb| *gb > 0.0).map(gb_to_bytes),
        memory_swap: req.memory_limit_gb.filter(|gb| *gb > 0.0).map(memory_swap),
        cap_add: (!privileged && !cap_add.is_empty()).then_some(cap_add),
        network_mode,
        ipc_mode: req.ipc_host.unwrap_or(false).then(|| "host".to_string()),
        devices: (!req.devices.is_empty()).then(|| {
            req.devices
                .iter()
                .map(|path| DeviceMapping {
                    path_on_host: Some(path.clone()),
                    path_in_container: Some(path.clone()),
                    cgroup_permissions: Some("rwm".into()),
                })
                .collect()
        }),
        port_bindings: None,
        ..Default::default()
    };

    ContainerCreateBody {
        image: Some(req.image.clone()),
        env: Some(
            req.env_vars
                .iter()
                .map(|(k, v)| format!("{k}={v}"))
                .collect(),
        ),
        labels: Some(label_map.clone().into_iter().collect::<HashMap<_, _>>()),
        // An empty entrypoint clears the image's, which is what lets the
        // native runtime start an idle container and exec into it.
        entrypoint: req.entrypoint_clear.unwrap_or(true).then(Vec::new),
        cmd: req.command.as_ref().and_then(super::decode_cmd),
        user: req.user.as_deref().map(resolve_user),
        host_config: Some(host_config),
        ..Default::default()
    }
}

/// Stop and remove a container. False when it was not there.
///
/// Stop **and remove**: a container that is merely stopped still owns its name
/// and its ports, so a redeploy of the same rank collides with the corpse of
/// the last one. `missing` is the only state that frees a rank's ports, and
/// this is what produces it.
///
/// This deliberately mirrors the Python `DockerService.stop_container`: a
/// not-found container is `false` (distinct from `true` after an actual stop),
/// and a genuine daemon failure is *logged and returned as `false`*, never
/// raised — teardown must not raise, but it must not lie about succeeding
/// either. `tests/test_container_service_contract.py` and
/// `test_agent_rust_interop.py` hold the two agents to that shared contract;
/// callers confirm removal via `get_container_status`, not this bool.
pub async fn stop_container(docker: &Docker, name: &str, timeout: Option<i32>) -> bool {
    let used_gpu = super::gpu_settle::uses_gpu(docker, name).await;
    let options = StopContainerOptionsBuilder::default()
        .t(timeout.unwrap_or(30))
        .build();
    match docker.stop_container(name, Some(options)).await {
        Ok(()) => {}
        Err(error) if is_not_found(&error) => return false,
        Err(error) => {
            tracing::error!(%name, %error, "failed to stop container");
            return false;
        }
    }
    let remove = RemoveContainerOptionsBuilder::default().force(true).build();
    let removed = match docker.remove_container(name, Some(remove)).await {
        Ok(()) => true,
        Err(error) if is_not_found(&error) => false,
        Err(error) => {
            tracing::error!(%name, %error, "failed to remove container");
            false
        }
    };
    if used_gpu {
        super::gpu_settle::settle().await;
    }
    removed
}

/// Three kinds of answer, and the difference between them is load-bearing.
///
/// Docker's own vocabulary (`running`, `exited`, `created`, `paused`,
/// `restarting`, `dead`) when the daemon described the container; `missing`
/// when the daemon said there is no such container; and `unknown` when the
/// daemon did not answer at all.
///
/// `unknown` is emphatically not `missing`. Nothing about a silent daemon is
/// evidence that a container is gone, and the orphan sweep frees a rank's
/// GPU and ports on exactly that evidence.
pub async fn get_container_status(docker: &Docker, name: &str) -> ContainerStatus {
    match docker
        .inspect_container(name, None::<InspectContainerOptions>)
        .await
    {
        Ok(response) => {
            let state = response.state.clone();
            let status = state
                .as_ref()
                .and_then(|s| s.status.as_ref())
                .map(|s| s.to_string())
                .unwrap_or_default();
            ContainerStatus {
                running: status == "running",
                status,
                id: response.id,
                state_json: state
                    .as_ref()
                    .and_then(|s| serde_json::to_string(s).ok())
                    .unwrap_or_else(|| "{}".into()),
                error: None,
            }
        }
        Err(error) if is_not_found(&error) => ContainerStatus {
            status: "missing".into(),
            running: false,
            id: None,
            state_json: "{}".into(),
            error: Some(format!("Container '{name}' not found")),
        },
        Err(error) => ContainerStatus {
            status: "unknown".into(),
            running: false,
            id: None,
            state_json: "{}".into(),
            error: Some(error.to_string()),
        },
    }
}

/// Execute a command inside a running container.
///
/// A detached exec returns an empty successful result, because there is
/// nothing to wait for and inventing an exit code for work that has not
/// finished would be a lie the caller cannot detect.
pub async fn exec_in_container(
    docker: &Docker,
    container: &str,
    command: Vec<String>,
    detach: bool,
    user: Option<&str>,
) -> DockerResult<ExecOutcome> {
    let config = bollard::models::ExecConfig {
        cmd: Some(command),
        attach_stdout: Some(!detach),
        attach_stderr: Some(!detach),
        // Unset means the container's own user. The sentinel resolves the
        // same way it does for `run_container`, so "the operator" means one
        // thing across both.
        user: user.map(resolve_user),
        ..Default::default()
    };
    let created = docker
        .create_exec(container, config)
        .await
        .map_err(OpError::from_docker)?;

    if detach {
        docker
            .start_exec(
                &created.id,
                Some(bollard::exec::StartExecOptions {
                    detach: true,
                    ..Default::default()
                }),
            )
            .await
            .map_err(OpError::from_docker)?;
        return Ok(ExecOutcome {
            returncode: 0,
            stdout: String::new(),
            stderr: String::new(),
        });
    }

    let started = docker
        .start_exec(&created.id, None)
        .await
        .map_err(OpError::from_docker)?;
    let (mut stdout, mut stderr) = (Tail::new(MAX_OUTPUT_BYTES), Tail::new(MAX_OUTPUT_BYTES));
    if let bollard::exec::StartExecResults::Attached { mut output, .. } = started {
        while let Some(chunk) = output.next().await {
            match chunk.map_err(OpError::from_docker)? {
                bollard::container::LogOutput::StdOut { message } => stdout.push(&message),
                bollard::container::LogOutput::StdErr { message } => stderr.push(&message),
                other => stdout.push(&other.into_bytes()),
            }
        }
    }
    let (stdout, stderr) = (stdout.finish(), stderr.finish());
    // Inspecting *after* draining: the exit code is only final once the
    // process has finished writing, and reading it early reports 0 for a
    // command that is about to fail.
    let inspected = docker
        .inspect_exec(&created.id)
        .await
        .map_err(OpError::from_docker)?;
    Ok(ExecOutcome {
        returncode: inspected.exit_code.unwrap_or(0) as i32,
        stdout,
        stderr,
    })
}

/// Whether the process a launch script exec'd is still in `container`.
///
/// The engine is an `exec` inside a keepalive container, so the container
/// outlives it; this is how the control plane tells the two apart without
/// running anything inside the container (no shell, no `pgrep` in the image).
/// The daemon's own process table answers: `answered` is false whenever it
/// could not be read — a missing or stopped container, a silent daemon, no
/// pattern to look for — and only `answered && !alive` is evidence of death.
pub async fn probe_serve_process(
    docker: &Docker,
    container: &str,
    patterns: &[String],
) -> ServeProcessProbe {
    let patterns: Vec<&str> = patterns
        .iter()
        .map(String::as_str)
        .filter(|p| !p.is_empty())
        .collect();
    if patterns.is_empty() {
        return unanswered("no command to look for");
    }
    match docker.top_processes(container, None::<TopOptions>).await {
        Ok(top) => serve_probe_from(
            top.titles.as_deref().unwrap_or_default(),
            top.processes.as_deref().unwrap_or_default(),
            &patterns,
        ),
        Err(error) => unanswered(&format!("could not read the process table: {error}")),
    }
}

fn unanswered(detail: &str) -> ServeProcessProbe {
    ServeProcessProbe {
        answered: false,
        alive: false,
        detail: detail.to_string(),
    }
}

/// Pure half of [`probe_serve_process`]: look for `patterns` in the command
/// column of a `top` answer. Without a command column there is nothing safe to
/// match (a pid or a user name could be mistaken for the engine), so the
/// answer is "could not tell" rather than a guess over the whole row.
fn serve_probe_from(
    titles: &[String],
    processes: &[Vec<String>],
    patterns: &[&str],
) -> ServeProcessProbe {
    let Some(column) = titles
        .iter()
        .position(|t| matches!(t.to_ascii_uppercase().as_str(), "CMD" | "COMMAND" | "ARGS"))
    else {
        return unanswered("the process table has no command column");
    };
    let alive = processes.iter().any(|row| {
        row.get(column)
            .is_some_and(|cell| patterns.iter().any(|p| contains_word(cell, p)))
    });
    ServeProcessProbe {
        answered: true,
        alive,
        detail: String::new(),
    }
}

/// Whether `pattern` is in `cell` as a whole word: the character before is
/// the start, whitespace or `/`, and the one after is the end or whitespace.
/// So `vllm` is in `/usr/local/bin/vllm serve m` and not in `vllm-bench` or
/// `a-vllm`; a full path pattern is matched the same way.
fn contains_word(cell: &str, pattern: &str) -> bool {
    if pattern.is_empty() {
        return false;
    }
    cell.match_indices(pattern).any(|(at, _)| {
        let before = cell[..at].chars().next_back();
        let after = cell[at + pattern.len()..].chars().next();
        before.is_none_or(|c| c.is_whitespace() || c == '/')
            && after.is_none_or(|c| c.is_whitespace())
    })
}

/// The tail of a container's stdout and stderr, interleaved as Docker sends it.
pub async fn get_logs(docker: &Docker, name: &str, tail: Option<i32>) -> DockerResult<String> {
    let options = LogsOptionsBuilder::default()
        .stdout(true)
        .stderr(true)
        .tail(&tail.unwrap_or(200).to_string())
        .build();
    let mut stream = docker.logs(name, Some(options));
    let mut out = Tail::new(MAX_OUTPUT_BYTES);
    while let Some(chunk) = stream.next().await {
        match chunk {
            Ok(line) => out.push(&line.into_bytes()),
            // A missing container is a *string*, not an error, because every
            // caller displays this and a 404 dump helps nobody.
            Err(error) if is_not_found(&error) => {
                return Ok(format!("Container '{name}' not found"))
            }
            Err(error) => return Err(OpError::from_docker(error)),
        }
    }
    Ok(out.finish())
}

/// The most of one output stream (an exec's stdout or stderr, a container's
/// logs) kept and sent: a command that prints without end must not grow the
/// agent without bound, or turn into a result past the protocol's message size
/// (which ends the whole session and cancels everything else on it).
pub const MAX_OUTPUT_BYTES: usize = 8 * 1024 * 1024;

/// The last `cap` bytes of a stream, and how many came before them. The end is
/// kept because it is where a command says why it stopped.
pub struct Tail {
    kept: Vec<u8>,
    cap: usize,
    dropped: u64,
}

impl Tail {
    pub fn new(cap: usize) -> Self {
        Tail {
            kept: Vec::new(),
            cap,
            dropped: 0,
        }
    }

    pub fn push(&mut self, bytes: &[u8]) {
        self.kept.extend_from_slice(bytes);
        // Trimmed only once it holds twice the cap, so a long stream costs one
        // move per `cap` bytes rather than one per chunk.
        if self.kept.len() > self.cap.saturating_mul(2) {
            self.trim();
        }
    }

    fn trim(&mut self) {
        if self.kept.len() > self.cap {
            let excess = self.kept.len() - self.cap;
            self.kept.drain(..excess);
            self.dropped += excess as u64;
        }
    }

    /// The kept text, led by a line that says what was cut when anything was.
    pub fn finish(mut self) -> String {
        self.trim();
        let text = String::from_utf8_lossy(&self.kept).into_owned();
        if self.dropped == 0 {
            text
        } else {
            format!(
                "[output truncated: the first {} bytes were dropped, the last {} follow]\n{text}",
                self.dropped,
                self.kept.len()
            )
        }
    }
}

/// Every spark-pulse managed container, filtered by label.
pub async fn list_managed(
    docker: &Docker,
    wanted: &BTreeMap<String, String>,
) -> DockerResult<Vec<ContainerInfo>> {
    let mut filters = HashMap::new();
    filters.insert("label".to_string(), labels::label_filter(wanted));
    let options = ListContainersOptionsBuilder::default()
        .all(true)
        .filters(&filters)
        .build();
    let summaries = docker
        .list_containers(Some(options))
        .await
        .map_err(OpError::from_docker)?;
    // Filtered again here, because the daemon's label filter and ours have to
    // agree and only one of them is ours.
    Ok(summaries
        .into_iter()
        .map(summary_to_info)
        .filter(|info| {
            let owned: BTreeMap<String, String> = info.labels.clone().into_iter().collect();
            labels::labels_match(&owned, wanted)
        })
        .collect())
}

/// The container carrying one deployment label, or None.
pub async fn by_deployment(
    docker: &Docker,
    deployment: &str,
) -> DockerResult<Option<ContainerInfo>> {
    let wanted: BTreeMap<String, String> =
        [(labels::DEPLOYMENT.to_string(), deployment.to_string())]
            .into_iter()
            .collect();
    let found: Vec<ContainerInfo> = list_unfiltered(docker, &wanted).await?;
    Ok(found.into_iter().next())
}

/// Every container carrying one recipe label.
pub async fn by_recipe(docker: &Docker, recipe: &str) -> DockerResult<Vec<ContainerInfo>> {
    let wanted: BTreeMap<String, String> = [(labels::RECIPE.to_string(), recipe.to_string())]
        .into_iter()
        .collect();
    list_unfiltered(docker, &wanted).await
}

/// The daemon's filter only — no second pass.
///
/// `get_container_by_deployment` and `get_container_by_recipe` in the Python
/// service do not re-filter, and this must not either: re-filtering would make
/// them disagree with it for a label whose value is empty.
async fn list_unfiltered(
    docker: &Docker,
    wanted: &BTreeMap<String, String>,
) -> DockerResult<Vec<ContainerInfo>> {
    let mut filters = HashMap::new();
    filters.insert("label".to_string(), labels::label_filter(wanted));
    let options = ListContainersOptionsBuilder::default()
        .all(true)
        .filters(&filters)
        .build();
    Ok(docker
        .list_containers(Some(options))
        .await
        .map_err(OpError::from_docker)?
        .into_iter()
        .map(summary_to_info)
        .collect())
}

fn summary_to_info(summary: ContainerSummary) -> ContainerInfo {
    let label_map: BTreeMap<String, String> =
        summary.labels.unwrap_or_default().into_iter().collect();
    let metadata = labels::from_labels(&label_map);
    ContainerInfo {
        id: summary.id.unwrap_or_default(),
        // Docker returns names with a leading slash; every caller wants the
        // name it asked for.
        name: summary
            .names
            .unwrap_or_default()
            .first()
            .map(|n| n.trim_start_matches('/').to_string())
            .unwrap_or_default(),
        status: summary.state.map(|s| s.to_string()).unwrap_or_default(),
        image: summary.image.unwrap_or_default(),
        metadata: Some(metadata),
        labels: label_map.into_iter().collect(),
    }
}

/// Whether an error is the daemon saying "no such thing".
///
/// By status code, not by message: the difference between "not there" and "we
/// could not ask" is the whole point of `get_container_status`'s three
/// answers, and a substring search over an English message is how the previous
/// transport got it wrong three times.
pub fn is_not_found(error: &bollard::errors::Error) -> bool {
    matches!(
        error,
        bollard::errors::Error::DockerResponseServerError {
            status_code: 404,
            ..
        }
    )
}

#[cfg(test)]
mod tests {
    #[test]
    fn an_unbounded_stream_keeps_its_tail_and_says_what_it_dropped() {
        let mut tail = Tail::new(10);
        for chunk in ["0123456789", "abcdef", "GHIJKLMNOPQRSTUVWXYZ"] {
            tail.push(chunk.as_bytes());
        }
        let text = tail.finish();
        assert!(text.ends_with("QRSTUVWXYZ"), "{text}");
        assert!(text.starts_with("[output truncated: the first 26 bytes were dropped"));
        assert!(!text.contains("abcdef"));
        // Under the cap nothing is added.
        let mut small = Tail::new(10);
        small.push(b"ok\n");
        assert_eq!(small.finish(), "ok\n");
        // A cut inside a character does not fail.
        let mut cut = Tail::new(3);
        cut.push("aé".as_bytes());
        cut.push("éé".as_bytes());
        assert!(cut.finish().contains("truncated"));
    }

    use super::*;
    use crate::proto::{Cmd, RunContainer};

    fn request(name: &str) -> RunContainer {
        RunContainer {
            image: "img:1".into(),
            name: name.into(),
            ..Default::default()
        }
    }

    fn config_for(req: &RunContainer) -> (ContainerCreateBody, BTreeMap<String, String>) {
        let mut metadata = req.metadata.clone().unwrap_or_default();
        let label_map = labels::prepare(&mut metadata, &req.name, &req.image);
        (
            create_config(req, &label_map, Some(ENGINE_OOM_SCORE_ADJ)),
            label_map,
        )
    }

    fn host(req: &RunContainer) -> HostConfig {
        config_for(req).0.host_config.unwrap()
    }

    #[test]
    fn an_engine_container_is_the_first_the_kernel_kills_when_the_guard_stops_runs() {
        let host = host(&RunContainer::default());
        assert_eq!(host.oom_score_adj, Some(500));
        let req = RunContainer::default();
        let mut metadata = req.metadata.clone().unwrap_or_default();
        let label_map = labels::prepare(&mut metadata, &req.name, &req.image);
        assert_eq!(
            create_config(&req, &label_map, None)
                .host_config
                .unwrap()
                .oom_score_adj,
            None
        );
    }

    #[test]
    fn only_an_engine_and_only_in_stop_mode_gets_the_score() {
        let engine: BTreeMap<String, String> =
            [(labels::DEPLOYMENT.to_string(), "d1".to_string())].into();
        let plain = BTreeMap::new();
        // No guard runs in a test: its mode is not `stop`, so nobody gets it.
        assert_eq!(oom_score_for(&engine), None);
        assert_eq!(oom_score_for(&plain), None);
    }

    fn row(pid: &str, cmd: &str) -> Vec<String> {
        vec!["1000".into(), pid.into(), cmd.into()]
    }

    fn titles() -> Vec<String> {
        ["UID", "PID", "CMD"].map(String::from).to_vec()
    }

    #[test]
    fn the_serve_process_is_found_by_its_program() {
        let table = vec![
            row("1", "sleep infinity"),
            row("9", "/usr/local/bin/vllm serve m"),
        ];
        let got = serve_probe_from(&titles(), &table, &["/tmp/launch.sh", "vllm"]);
        assert!(got.answered && got.alive);
    }

    #[test]
    fn a_program_is_matched_at_a_word_boundary() {
        assert!(contains_word("/usr/bin/python3 /opt/vllm serve", "vllm"));
        assert!(contains_word("vllm serve m", "vllm"));
        assert!(!contains_word("vllm-bench run", "vllm"));
        assert!(!contains_word("sleep vllm.log", "vllm"));
        assert!(!contains_word("run my-vllm serve", "vllm"));
        assert!(!contains_word("anything", ""));
    }

    #[test]
    fn a_table_with_only_the_keepalive_says_the_engine_is_gone() {
        let table = vec![row("1", "sleep infinity")];
        let got = serve_probe_from(&titles(), &table, &["/tmp/launch.sh", "vllm"]);
        assert!(got.answered && !got.alive);
    }

    #[test]
    fn a_pid_column_cannot_match_a_pattern() {
        let table = vec![row("4242", "sleep infinity")];
        let got = serve_probe_from(&titles(), &table, &["4242"]);
        assert!(got.answered && !got.alive);
    }

    #[test]
    fn a_table_with_no_command_column_cannot_answer() {
        let titles = ["UID", "PID"].map(String::from).to_vec();
        let table = vec![vec!["1000".to_string(), "9".to_string()]];
        let got = serve_probe_from(&titles, &table, &["vllm"]);
        assert!(!got.answered && got.detail.contains("command column"));
    }

    #[test]
    fn nothing_to_look_for_is_not_an_answer() {
        let got = unanswered("no command to look for");
        assert!(!got.answered && !got.detail.is_empty());
    }

    #[test]
    fn no_user_asked_for_leaves_the_image_alone() {
        assert_eq!(config_for(&request("c")).0.user, None);
    }

    #[test]
    fn the_agent_sentinel_becomes_this_process_identity() {
        // The control plane cannot know a peer's uid, so it sends the
        // sentinel and the node answers with its own — the operator whose
        // Hugging Face cache is bind-mounted into the engine.
        let mut req = request("c");
        req.user = Some(AGENT_USER.into());
        let expected = unsafe { format!("{}:{}", libc::geteuid(), libc::getegid()) };
        assert_eq!(config_for(&req).0.user, Some(expected));
    }

    #[test]
    fn an_explicit_user_is_passed_through_verbatim() {
        let mut req = request("c");
        req.user = Some("1000:1000".into());
        assert_eq!(config_for(&req).0.user.as_deref(), Some("1000:1000"));
    }

    #[test]
    fn a_rank_never_restarts() {
        // A rank is one member of a sharded gang. A rebooting node must not
        // resurrect it into a deployment that was torn down.
        let policy = host(&request("c")).restart_policy.unwrap();
        assert_eq!(policy.name, Some(RestartPolicyNameEnum::NO));
    }

    #[test]
    fn every_container_asks_for_the_gpu() {
        let requests = host(&request("c")).device_requests.unwrap();
        assert_eq!(requests.len(), 1);
        assert_eq!(requests[0].count, Some(-1));
        assert_eq!(
            requests[0].capabilities,
            Some(vec![vec!["gpu".to_string()]])
        );
    }

    #[test]
    fn swap_is_the_memory_limit_plus_ten_gigabytes() {
        // Unset swap means *unlimited*, which is worse than a rank that swaps.
        let mut req = request("c");
        req.memory_limit_gb = Some(100.0);
        let config = host(&req);
        assert_eq!(config.memory, Some(100 * 1024 * 1024 * 1024));
        assert_eq!(config.memory_swap, Some(110 * 1024 * 1024 * 1024));
    }

    #[test]
    fn no_memory_limit_means_no_swap_limit_either() {
        let config = host(&request("c"));
        assert_eq!(config.memory, None);
        assert_eq!(config.memory_swap, None);
    }

    #[test]
    fn the_defaults_are_the_ones_docker_service_publishes() {
        let config = host(&request("c"));
        assert_eq!(config.shm_size, Some(64 * 1024 * 1024 * 1024));
        assert_eq!(config.pids_limit, Some(4096));
        assert_eq!(config.privileged, Some(true));
        assert_eq!(config.auto_remove, Some(true));
        let ulimits = config.ulimits.unwrap();
        assert_eq!(ulimits[0].name.as_deref(), Some("nofile"));
        assert_eq!(ulimits[0].soft, Some(1_048_576));
        assert_eq!(ulimits[0].hard, Some(1_048_576));
    }

    #[test]
    fn host_networking_unless_ports_are_published() {
        // The rendezvous needs host networking; published ports and host
        // networking are mutually exclusive, so publishing implies bridge.
        assert_eq!(host(&request("c")).network_mode.as_deref(), Some("host"));

        let mut with_ports = request("c");
        with_ports.port_mappings = vec!["8000:8000".into()];
        assert_eq!(host(&with_ports).network_mode, None);

        // An explicit answer is honoured either way.
        let mut forced = request("c");
        forced.port_mappings = vec!["8000:8000".into()];
        forced.network_host = Some(true);
        assert_eq!(host(&forced).network_mode.as_deref(), Some("host"));

        let mut refused = request("c");
        refused.network_host = Some(false);
        assert_eq!(host(&refused).network_mode, None);
    }

    #[test]
    fn ipc_lock_is_added_only_when_it_has_to_be() {
        // A privileged container already has it. An unprivileged one needs it
        // or NCCL silently falls back off the fabric.
        assert_eq!(host(&request("c")).cap_add, None);

        let mut unprivileged = request("c");
        unprivileged.privileged = Some(false);
        let caps = host(&unprivileged).cap_add.unwrap();
        assert!(caps.contains(&"IPC_LOCK".to_string()));

        // And not twice, when the caller already asked for it.
        let mut asked = request("c");
        asked.privileged = Some(false);
        asked.cap_add = vec!["IPC_LOCK".into()];
        let caps = host(&asked).cap_add.unwrap();
        assert_eq!(caps.iter().filter(|c| *c == "IPC_LOCK").count(), 1);
    }

    #[test]
    fn caches_mount_at_the_same_path_inside_and_out() {
        // Which is what makes a path in a recipe mean the same thing on either
        // side of the container boundary.
        let mut req = request("c");
        req.cache_dirs = vec!["/home/spark/.cache/vllm".into()];
        req.mounts = [("/models".to_string(), "/mnt/models".to_string())]
            .into_iter()
            .collect();
        let binds = host(&req).binds.unwrap();
        assert!(binds.contains(&"/home/spark/.cache/vllm:/home/spark/.cache/vllm:rw".to_string()));
        assert!(binds.contains(&"/models:/mnt/models:rw".to_string()));
    }

    #[test]
    fn devices_are_exposed_read_write_mknod() {
        let mut req = request("c");
        req.devices = vec!["/dev/infiniband".into()];
        let devices = host(&req).devices.unwrap();
        assert_eq!(devices[0].path_on_host.as_deref(), Some("/dev/infiniband"));
        assert_eq!(
            devices[0].path_in_container.as_deref(),
            Some("/dev/infiniband")
        );
        assert_eq!(devices[0].cgroup_permissions.as_deref(), Some("rwm"));
    }

    #[test]
    fn clearing_the_entrypoint_is_what_lets_a_rank_be_exec_into() {
        // The native runtime starts an idle container and execs the serve
        // script into it, which only works if the image's entrypoint is gone.
        let config = config_for(&request("c")).0;
        assert_eq!(config.entrypoint, Some(vec![]));

        let mut keep = request("c");
        keep.entrypoint_clear = Some(false);
        assert_eq!(config_for(&keep).0.entrypoint, None);
    }

    #[test]
    fn a_shell_command_and_an_argv_are_not_the_same_thing() {
        let mut shell = request("c");
        shell.command = Some(Cmd {
            form: Some(crate::proto::cmd::Form::Shell("sleep infinity".into())),
        });
        assert_eq!(
            config_for(&shell).0.cmd,
            Some(vec!["sh".into(), "-c".into(), "sleep infinity".into()])
        );

        let mut argv = request("c");
        argv.command = Some(Cmd {
            form: Some(crate::proto::cmd::Form::Argv(crate::proto::Argv {
                parts: vec!["sleep".into(), "infinity".into()],
            })),
        });
        assert_eq!(
            config_for(&argv).0.cmd,
            Some(vec!["sleep".into(), "infinity".into()])
        );
    }

    #[test]
    fn the_environment_and_the_labels_both_reach_the_container() {
        let mut req = request("c");
        req.env_vars = [("RANK".to_string(), "0".to_string())]
            .into_iter()
            .collect();
        let (config, label_map) = config_for(&req);
        assert!(config.env.unwrap().contains(&"RANK=0".to_string()));
        let applied = config.labels.unwrap();
        assert_eq!(
            applied.get(labels::MANAGED).map(String::as_str),
            Some("true")
        );
        assert_eq!(applied.get(labels::NAME).map(String::as_str), Some("c"));
        assert_eq!(applied.len(), label_map.len());
    }

    #[test]
    fn an_extra_ulimit_is_added_and_nofile_cannot_be_overridden() {
        let mut req = request("c");
        req.ulimits = [
            ("nofile".to_string(), "10".to_string()),
            ("memlock".to_string(), "-1:-1".to_string()),
            ("stack".to_string(), "67108864".to_string()),
        ]
        .into_iter()
        .collect();
        let ulimits = host(&req).ulimits.unwrap();
        let nofile: Vec<_> = ulimits
            .iter()
            .filter(|u| u.name.as_deref() == Some("nofile"))
            .collect();
        assert_eq!(nofile.len(), 1, "nofile must not be duplicated");
        assert_eq!(nofile[0].soft, Some(1_048_576), "nofile is not overridable");
        let stack = ulimits
            .iter()
            .find(|u| u.name.as_deref() == Some("stack"))
            .unwrap();
        // One value means soft and hard are the same, as Python's partition does.
        assert_eq!(stack.soft, Some(67_108_864));
        assert_eq!(stack.hard, Some(67_108_864));
        let memlock = ulimits
            .iter()
            .find(|u| u.name.as_deref() == Some("memlock"))
            .unwrap();
        assert_eq!(memlock.soft, Some(-1));
        assert_eq!(memlock.hard, Some(-1));
    }
}
