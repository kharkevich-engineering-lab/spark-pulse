//! Running one command against this machine's Docker daemon.
//!
//! Two rules govern everything here, and they are the reason the agent exists
//! rather than being a convenience:
//!
//! **Outcomes travel as payload, never as a status.** `execute` does not fail.
//! Every path returns a `CommandResult` whose outcome is a typed success or a
//! `CommandFailure`. A result that arrives means the node was reachable and
//! the outcome is definite; no result means unreachable and unknown. A
//! gracefully shutting-down gRPC server also returns UNAVAILABLE, so a status
//! code cannot carry that distinction and is never asked to.
//!
//! **Fencing happens at the resource.** A command carrying an epoch older than
//! the highest this agent has seen is refused *here* — by the process that
//! owns the Docker daemon — so a command issued by a control plane that has
//! since been replaced cannot act even if it is still in flight somewhere.
//! There is no leader election to be on the wrong side of. Epoch 0 is "no
//! epoch" and is refused as well once a mark exists; the mark itself is kept
//! on disk and only `--reset-epoch` lowers it.

pub mod artifacts;
pub mod bounded;
pub mod cache;
pub mod checks;
pub mod containers;
pub mod copy;
pub mod cpu;
pub mod download;
pub mod fabric;
pub mod gpu_sensor;
mod gpu_settle;
pub mod guard;
pub mod guard_stop;
pub mod helper;
pub mod host_events;
pub mod images;
pub mod labels;
pub mod libpod;
pub mod memory;
pub mod native;
pub mod outbound;
pub mod peer;
pub mod processes;
pub mod selfupdate;
pub mod serve;
pub mod snapshots;
pub mod socket;
pub mod stats;
pub mod thermal;
pub mod waiting;

use std::collections::BTreeMap;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::Arc;

use crate::apple_model;
use crate::facts;
use crate::proto::{
    agent_message, command, command_result, AgentMessage, Command, CommandFailure, CommandResult,
    ContainerList, ContainerRef, ImageList, ImageRef, NodeFacts, Progress, PullProgress,
    StringList, StringValue,
};

/// The exception class name the control plane re-raises for a stale epoch.
///
/// These names are interop surface: `CommandFailure.type` carries the class
/// name so a caller can react to the *kind* of failure without matching on a
/// message, and `spark_pulse.agent.sync_service.CONTRACT_EXCEPTIONS` maps some
/// of them back to real Python exception types. A name invented here that
/// Python does not know becomes a generic `NodeOperationError`, which is
/// correct but less useful — so they are the Python names.
pub const STALE_EPOCH: &str = "StaleEpochError";

/// The epoch could not be written down. Not staleness: the command may be
/// perfectly current, it is refused because acting on a mark that cannot be
/// remembered would let a restart forget it.
pub const EPOCH_PERSIST: &str = "EpochPersistError";

/// A failure with the *name of the exception* the control plane should see.
///
/// `CommandFailure.type` carries a class name so a caller can react to the
/// kind of failure without matching on a message, and
/// `spark_pulse.agent.sync_service.CONTRACT_EXCEPTIONS` maps some of them back
/// to real Python exception types — `PullCancelled` is caught by type in three
/// places, and a cancelled pull arriving as a generic error would be recorded
/// as a deployment failure instead of a teardown.
#[derive(Debug, Clone)]
pub struct OpError {
    pub kind: String,
    pub message: String,
}

impl OpError {
    pub fn new(kind: &str, message: impl Into<String>) -> Self {
        Self {
            kind: kind.to_string(),
            message: message.into(),
        }
    }

    /// A Docker error, named the way the Python service names it.
    ///
    /// `DockerService` lets the SDK's exceptions propagate and the agent
    /// records their class name, so anything the daemon refuses arrives as a
    /// `RuntimeError` there. Matching that keeps the two agents' failures
    /// indistinguishable to a caller, which is what lets one replace the other
    /// without every error handler needing to know which is running.
    pub fn from_docker(error: bollard::errors::Error) -> Self {
        Self::new("RuntimeError", error.to_string())
    }
}

pub type DockerResult<T> = std::result::Result<T, OpError>;

/// What one command is allowed to know about the session running it.
///
/// Two things, and both exist so a long operation stays answerable while it
/// runs: whether it has been asked to stop, and where to report progress.
pub struct CommandContext {
    pub cancel: Arc<AtomicBool>,
    pub progress: Option<ProgressSink>,
}

impl CommandContext {
    /// A context for an operation nobody is watching and nobody will cancel.
    pub fn detached() -> Self {
        Self {
            cancel: Arc::new(AtomicBool::new(false)),
            progress: None,
        }
    }
}

/// Where pull progress goes: onto the same stream the command arrived on.
pub struct ProgressSink {
    command_id: String,
    outbox: tokio::sync::mpsc::Sender<AgentMessage>,
}

impl ProgressSink {
    pub fn new(command_id: String, outbox: tokio::sync::mpsc::Sender<AgentMessage>) -> Self {
        Self { command_id, outbox }
    }

    /// Report progress, or drop it.
    ///
    /// `try_send`, deliberately: **a progress message is never an outcome**.
    /// If the outbox is full the pull must keep pulling rather than wait for
    /// room to describe itself, and a caller that misses an intermediate
    /// percentage has lost nothing — the result is what says the pull
    /// finished.
    fn send(&self, pull: PullProgress) {
        self.deliver(Progress {
            command_id: self.command_id.clone(),
            pull: Some(pull),
            snapshot: None,
        });
    }

    /// A snapshot download's progress, on the same stream and under the same
    /// rule: dropped rather than waited for.
    fn send_snapshot(&self, snapshot: crate::proto::SnapshotProgress) {
        self.deliver(Progress {
            command_id: self.command_id.clone(),
            pull: None,
            snapshot: Some(snapshot),
        });
    }

    fn deliver(&self, progress: Progress) {
        let message = AgentMessage {
            body: Some(agent_message::Body::Progress(progress)),
        };
        if self.outbox.try_send(message).is_err() {
            tracing::trace!(command = %self.command_id, "dropped a progress event");
        }
    }
}

/// A `Cmd` as Docker wants it: an argv list, or a shell string split the way
/// `DockerService` hands one to the SDK.
///
/// The proto keeps the two forms apart because they mean different things — an
/// argv list is executed directly, a shell string goes through `sh -c` — and
/// collapsing them is how a command containing a space becomes two arguments.
pub fn decode_cmd(cmd: &crate::proto::Cmd) -> Option<Vec<String>> {
    use crate::proto::cmd::Form;
    match cmd.form.as_ref()? {
        Form::Argv(argv) => Some(argv.parts.clone()),
        Form::Shell(shell) => Some(vec!["sh".into(), "-c".into(), shell.clone()]),
    }
}

/// An outbound reading, and when it was stored (monotonic).
struct Stored {
    reach: crate::proto::OutboundReach,
    at: std::time::Instant,
    /// From a one-off check, which expires; a periodic one is refreshed.
    manual: bool,
}

/// Executes commands against this machine's Docker daemon.
pub struct Executor {
    docker: Option<bollard::Docker>,
    /// The last runtime a detection answered with, kept for when the daemon
    /// accepts a connection and never answers.
    last_runtime: std::sync::Mutex<Option<facts::ContainerRuntime>>,
    /// The unix socket the daemon answered on, when it is one: where
    /// Podman's own API is reached for a create (#167).
    socket: Option<std::path::PathBuf>,
    epoch: Arc<AtomicU64>,
    /// Where the high-water mark is kept so a restart does not forget it, and
    /// the lock that keeps two writers from landing out of order.
    epoch_dir: Option<std::path::PathBuf>,
    epoch_write: Arc<std::sync::Mutex<()>>,
    /// The last outbound-reachability check (#295); `None` until asked.
    reach: Arc<std::sync::Mutex<Option<Stored>>>,
    manual_ttl: std::time::Duration,
    /// The periodic check of this session, if one is running.
    reach_task: std::sync::Mutex<Option<tokio::task::JoinHandle<()>>>,
    /// Serialises outbound probes (held across the check and the install).
    probe_lock: tokio::sync::Mutex<()>,
    /// Bumped by `stop_outbound`; a check started under an older one is dropped.
    generation: Arc<AtomicU64>,
    loops_alive: Arc<AtomicUsize>,
    period: std::time::Duration,
    /// The privileged helper's units: what the agent last found them to be (#249).
    helper: helper::Cache,
    /// The ring of host events the control plane polls (#254).
    host_events: Arc<host_events::Hub>,
    /// The snapshot serves open for peers (#294); empty is the normal state.
    serves: serve::Serves,
    /// Where a serve takes this node's certificate from, when not the
    /// identity directory (tests).
    serve_identity: Option<serve::Identity>,
}

/// The `CommandFailure.type` of a command whose operation this agent does not
/// know (the oneof arrived empty: it is from a newer control plane). Agents
/// from before this answered the same words as `ValueError`; the control plane
/// reads both through `spark_pulse.agent.errors.agent_too_old`, and
/// `tests/test_agent_text_contract.py` holds the two sides to one another.
pub const UNKNOWN_OP: &str = "UnknownOp";

/// The words that go with it, and the older agents' whole answer.
pub const NO_OP_TEXT: &str = "command carries no op";

/// How long runtime detection may take. A daemon that accepts the connection
/// and never answers would otherwise hold the Hello and every heartbeat (both
/// collect facts) for as long as the request timeout, and the node would read
/// as gone while it is up.
const RUNTIME_DETECT_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(3);

/// Run `detect` for at most `limit`. An answer is remembered; a daemon that
/// did not answer in time keeps the last answer (or none, when it never has
/// answered), and the reason is logged: a wedged daemon is not a stopped one,
/// and neither erases what was known.
async fn bounded_runtime(
    last: &std::sync::Mutex<Option<facts::ContainerRuntime>>,
    limit: std::time::Duration,
    detect: impl std::future::Future<Output = facts::ContainerRuntime>,
) -> facts::ContainerRuntime {
    match tokio::time::timeout(limit, detect).await {
        Ok(runtime) => {
            // An empty answer is the daemon not answering a question it was
            // asked, not news: it does not displace a real one.
            if !runtime.name.is_empty() {
                *last.lock().unwrap_or_else(|e| e.into_inner()) = Some(runtime.clone());
            }
            runtime
        }
        Err(_) => {
            let kept = last.lock().unwrap_or_else(|e| e.into_inner()).clone();
            tracing::warn!(
                limit_secs = limit.as_secs(),
                kept = kept.as_ref().map_or("none", |r| r.name.as_str()),
                "the container daemon accepted a connection and did not answer; \
                 keeping the last known runtime"
            );
            let reason = format!(
                "the container daemon accepted a connection and did not answer within {}s",
                limit.as_secs()
            );
            // The last answer, said to be old; or nothing, said to be unknown
            // (an empty runtime with this reason is not "none installed").
            facts::ContainerRuntime {
                unknown: reason,
                ..kept.unwrap_or_default()
            }
        }
    }
}

impl Executor {
    /// The unix socket the daemon answered on, when it is one: where the
    /// memory guard's `stop` mode writes.
    pub fn socket_path(&self) -> Option<&std::path::Path> {
        self.socket.as_deref()
    }

    /// Connect to the node's daemon, or record that we could not.
    ///
    /// A node whose daemon is down still starts, connects and *reports* that
    /// its daemon is down. Failing to construct here would mean the node never
    /// appears at all, and "unreachable" is a much worse description of a
    /// machine that is running fine with a stopped Docker. Which socket is
    /// `socket::connect`'s decision.
    pub async fn connect() -> Self {
        let daemon = socket::connect().await;
        Self {
            docker: daemon.docker,
            last_runtime: std::sync::Mutex::new(None),
            socket: daemon.socket,
            epoch: Arc::new(AtomicU64::new(0)),
            epoch_dir: None,
            epoch_write: Arc::new(std::sync::Mutex::new(())),
            reach: Arc::new(std::sync::Mutex::new(None)),
            manual_ttl: outbound::MANUAL_TTL,
            reach_task: std::sync::Mutex::new(None),
            probe_lock: tokio::sync::Mutex::new(()),
            generation: Arc::new(AtomicU64::new(0)),
            loops_alive: Arc::new(AtomicUsize::new(0)),
            period: outbound::PERIOD,
            helper: helper::Cache::new(helper::Paths::default()),
            host_events: Arc::new(host_events::Hub::new(helper::Paths::default())),
            serves: serve::Serves::default(),
            serve_identity: None,
        }
    }

    /// Serve snapshots as this identity rather than the one in the identity
    /// directory, for tests.
    pub fn with_serve_identity(mut self, identity: serve::Identity) -> Self {
        self.serve_identity = Some(identity);
        self
    }

    /// How many snapshot serves are open.
    pub fn serve_count(&self) -> usize {
        self.serves.count()
    }

    /// The identity a serve presents: its certificate, key, trust bundle and id.
    fn serving_identity(&self) -> DockerResult<serve::Identity> {
        if let Some(identity) = &self.serve_identity {
            return Ok(identity.clone());
        }
        let directory = self.epoch_dir.as_deref().ok_or_else(|| {
            OpError::new(
                "RuntimeError",
                "this agent has no identity directory to serve with",
            )
        })?;
        let identity = crate::identity::AgentIdentity::load(directory)
            .map_err(|e| OpError::new("RuntimeError", format!("reading the identity: {e:#}")))?
            .ok_or_else(|| OpError::new("RuntimeError", "this node has no identity yet"))?;
        Ok(serve::Identity {
            node_id: identity.meta.node_id.clone(),
            certificate_pem: identity.certificate_pem.clone(),
            key_pem: identity.key_pem.clone(),
            trust_bundle_pem: identity.trust_bundle_pem.clone(),
        })
    }

    /// Download a snapshot from the Hub (#287).
    async fn download_snapshot(
        &self,
        req: crate::proto::DownloadSnapshot,
        context: CommandContext,
    ) -> DockerResult<crate::proto::SnapshotTransfer> {
        let progress = snapshot_progress(req.want_progress, context.progress);
        let identity = match req.peer {
            Some(_) => Some(self.serving_identity()?),
            None => None,
        };
        download::run(req, context.cancel, progress, identity).await
    }

    /// Look for the helper's sockets somewhere else, for tests.
    pub fn with_helper_paths(mut self, paths: helper::Paths) -> Self {
        self.host_events = Arc::new(host_events::Hub::new(paths.clone()));
        self.helper = helper::Cache::new(paths);
        self
    }

    /// Keep the epoch high-water mark in `directory` (the identity's), and
    /// start from whatever it already holds. Without this a restarted agent
    /// forgets which control plane replaced the last one, and a stale
    /// controller's commands are accepted again.
    ///
    /// Fails closed: a file that exists but cannot be read or parsed is an
    /// error, never 0.
    pub fn with_epoch_dir(mut self, directory: &std::path::Path) -> anyhow::Result<Self> {
        let stored = crate::identity::load_epoch(directory)?;
        // A reset done while the agent was stopped is already in the file.
        crate::identity::take_reset_marker(directory);
        self.epoch = Arc::new(AtomicU64::new(stored));
        self.epoch_dir = Some(directory.to_path_buf());
        Ok(self)
    }

    /// End the periodic outbound check and forget its answer: a session that
    /// is over, or a control plane that no longer reads the fact, leaves no
    /// request being made and no stale reading being reported. A check already
    /// in flight finishes into nothing: the generation it started under is gone.
    ///
    /// The generation is bumped while both locks are held, and a check stores
    /// and installs only after re-reading it under the same locks, so no store
    /// or install can land between the bump and the clearing.
    pub fn stop_outbound(&self) {
        let mut reach = self.reach.lock().unwrap_or_else(|e| e.into_inner());
        let mut task = self.reach_task.lock().unwrap_or_else(|e| e.into_inner());
        self.generation.fetch_add(1, Ordering::SeqCst);
        if let Some(task) = task.take() {
            task.abort();
        }
        *reach = None;
    }

    /// A shorter period for the periodic check, for tests.
    #[cfg(test)]
    pub fn with_period(mut self, period: std::time::Duration) -> Self {
        self.period = period;
        self
    }

    /// The reading as it stands now: `None` when there is none or a one-off
    /// one has outlived its life. Expiry is on the monotonic clock, from when
    /// the reading was stored; `checked_unix` is only for display. The age goes
    /// out with it so the control plane never has to compare two wall clocks.
    fn current_reading(&self) -> Option<crate::proto::OutboundReach> {
        let mut slot = self.reach.lock().unwrap_or_else(|e| e.into_inner());
        let stored = slot.as_ref()?;
        let age = stored.at.elapsed();
        if stored.manual && age >= self.manual_ttl {
            *slot = None;
            return None;
        }
        let mut reading = stored.reach.clone();
        reading.age_seconds = age.as_secs() as i64;
        Some(reading)
    }

    /// A shorter life for a one-off reading, for tests.
    #[cfg(test)]
    pub fn with_manual_ttl(mut self, ttl: std::time::Duration) -> Self {
        self.manual_ttl = ttl;
        self
    }

    /// How many periodic outbound loops are alive (there is never more than one).
    pub fn outbound_loops(&self) -> usize {
        self.loops_alive.load(Ordering::SeqCst)
    }

    /// Check now, store the answer, and when `periodic` keep checking every
    /// period until `stop_outbound`. Replaces any running loop.
    ///
    /// Serialised: the lock is held across the first check and the install, so
    /// two overlapping periodic probes cannot each start a loop, and whatever
    /// handle is present at install time is aborted. A `stop_outbound` that
    /// lands during the check bumps the generation, and this then neither
    /// stores the answer nor installs a loop.
    pub async fn probe_outbound(
        &self,
        hf_endpoints: Vec<String>,
        registries: Vec<String>,
        periodic: bool,
    ) -> crate::proto::OutboundReach {
        // Read before queueing behind another probe: a stop that lands while
        // this one waits must discard it, not be overtaken by it.
        let generation = self.generation.load(Ordering::SeqCst);
        let _serial = self.probe_lock.lock().await;
        if self.generation.load(Ordering::SeqCst) != generation {
            return crate::proto::OutboundReach::default();
        }
        let first = outbound::check(&hf_endpoints, &registries).await;
        let mut reach = self.reach.lock().unwrap_or_else(|e| e.into_inner());
        let mut handle = self.reach_task.lock().unwrap_or_else(|e| e.into_inner());
        if self.generation.load(Ordering::SeqCst) != generation {
            return first;
        }
        *reach = Some(Stored {
            reach: first.clone(),
            at: std::time::Instant::now(),
            manual: !periodic,
        });
        if periodic {
            let slot = Arc::clone(&self.reach);
            let current = Arc::clone(&self.generation);
            let alive = Arc::clone(&self.loops_alive);
            let period = self.period;
            alive.fetch_add(1, Ordering::SeqCst);
            let task = crate::tasks::vital("outbound check", async move {
                struct Alive(Arc<AtomicUsize>);
                impl Drop for Alive {
                    fn drop(&mut self) {
                        self.0.fetch_sub(1, Ordering::SeqCst);
                    }
                }
                let _alive = Alive(alive);
                loop {
                    tokio::time::sleep(period).await;
                    let next = outbound::check(&hf_endpoints, &registries).await;
                    let mut slot = slot.lock().unwrap_or_else(|e| e.into_inner());
                    if current.load(Ordering::SeqCst) != generation {
                        return;
                    }
                    *slot = Some(Stored {
                        reach: next,
                        at: std::time::Instant::now(),
                        manual: false,
                    });
                }
            });
            if let Some(old) = handle.replace(task) {
                old.abort();
            }
        }
        first
    }

    /// How a container is created on this node: through Podman's own API
    /// when the daemon is Podman, else Docker's (#165, #167).
    async fn create_via(&self) -> DockerResult<containers::CreateVia<'_>> {
        if self.container_runtime().await.name != "podman" {
            return Ok(containers::CreateVia::Docker);
        }
        let Some(socket) = self.socket.as_deref() else {
            return Err(OpError::new(
                "RuntimeError",
                "this node runs Podman over a socket that is not a unix socket, \
                 and Podman's own API is needed to attach a GPU",
            ));
        };
        let gpu = libpod::gpu_device(&facts::cdi_devices()).ok_or_else(libpod::no_gpu_device)?;
        Ok(containers::CreateVia::Libpod { socket, gpu })
    }

    /// The highest controller epoch seen.
    pub fn epoch(&self) -> u64 {
        self.epoch.load(Ordering::SeqCst)
    }

    /// Where the high-water mark is kept, when it is.
    pub fn epoch_dir(&self) -> Option<&std::path::Path> {
        self.epoch_dir.as_deref()
    }

    /// Re-read the epoch file before a dial. This is the one sanctioned way
    /// the in-memory mark goes down: `--reset-epoch` removes the file and
    /// leaves an `epoch.reset` marker, and only with that marker does the next
    /// attempt lower the mark. A missing file without it is damage: the mark is
    /// kept and written back. A file that cannot be read leaves the mark alone.
    pub async fn reload_epoch(&self) {
        let Some(directory) = self.epoch_dir.clone() else {
            return;
        };
        let mark = Arc::clone(&self.epoch);
        let lock = Arc::clone(&self.epoch_write);
        let reread = tokio::task::spawn_blocking(move || {
            let _guard = lock.lock().unwrap_or_else(|e| e.into_inner());
            let reset = crate::identity::take_reset_marker(&directory);
            let stored = match crate::identity::load_epoch(&directory) {
                Ok(stored) => stored,
                Err(error) => {
                    tracing::warn!("re-reading the stored epoch: {error:#}");
                    return;
                }
            };
            let held = mark.load(Ordering::SeqCst);
            if reset {
                mark.store(stored, Ordering::SeqCst);
                tracing::warn!(
                    "--reset-epoch: the epoch mark is now {stored} (was {held} in memory)"
                );
            } else if stored < held {
                // Raised by another process we take over; lowered or removed by
                // nobody who said so. Keep what was obeyed, and put it back.
                tracing::error!(
                    "the epoch file says {stored} but {held} was obeyed and no reset was \
                     asked for; keeping {held} and writing it back"
                );
                if let Err(error) = crate::identity::store_epoch(&directory, held) {
                    tracing::error!("writing the epoch back: {error:#}");
                }
            } else {
                mark.fetch_max(stored, Ordering::SeqCst);
            }
        })
        .await;
        if let Err(error) = reread {
            tracing::warn!("re-reading the stored epoch did not finish: {error}");
        }
    }

    /// Record a controller epoch, keeping the highest.
    ///
    /// Persist, then publish: the file is written first and the in-memory
    /// mark raised only once it is durable, so a mark that was acted on is a
    /// mark that survives a restart. The write is an fsync, so it runs on the
    /// blocking pool rather than on an async worker.
    pub async fn note_epoch(&self, epoch: u64) -> Result<(), String> {
        if epoch <= self.epoch() {
            return Ok(());
        }
        let mark = Arc::clone(&self.epoch);
        let lock = Arc::clone(&self.epoch_write);
        let directory = self.epoch_dir.clone();
        let outcome = tokio::task::spawn_blocking(move || {
            let _guard = lock.lock().unwrap_or_else(|e| e.into_inner());
            if epoch <= mark.load(Ordering::SeqCst) {
                return Ok(());
            }
            if let Some(directory) = directory {
                crate::identity::store_epoch(&directory, epoch)
                    .map_err(|error| format!("{error:#}"))?;
            }
            mark.fetch_max(epoch, Ordering::SeqCst);
            Ok(())
        })
        .await;
        match outcome {
            Ok(result) => result,
            Err(error) => Err(format!("the epoch write did not finish: {error}")),
        }
    }

    /// Whether a command epoch is older than the one on record. Epoch 0 is
    /// "no epoch", which only a node that has seen none accepts.
    pub fn is_stale(&self, epoch: u64) -> bool {
        epoch < self.epoch()
    }

    /// A `Welcome` from a control plane older than one already seen ends the
    /// session; the high-water mark is kept.
    pub async fn accept_welcome(&self, epoch: u64) -> Result<(), String> {
        if self.is_stale(epoch) {
            return Err(format!(
                "{STALE_EPOCH}: welcome epoch {epoch} is older than {}; a newer \
                 control plane has taken over",
                self.epoch()
            ));
        }
        self.note_epoch(epoch).await.map_err(|error| {
            format!("{EPOCH_PERSIST}: cannot persist welcome epoch {epoch}: {error}")
        })
    }

    /// What the daemon on the agent's socket is: its version, and which
    /// runtime it is (Docker, or Podman through its compat API) and whether
    /// it runs rootless. Empty when there is no daemon.
    ///
    /// Podman is recognised by its `/_ping` headers and never asked
    /// `/version` or `/info`, which on Podman 4.9 cost seconds of CPU each
    /// (#211).
    ///
    /// Asked on every heartbeat, so it must never be the thing that first
    /// connects: a daemon that is down would then stop the heartbeat and the
    /// node would report as unreachable rather than as having no daemon.
    /// `/info` failing on its own leaves the runtime named and `rootless`
    /// false rather than losing the version too.
    pub async fn container_runtime(&self) -> facts::ContainerRuntime {
        if self.docker.is_none() {
            return facts::ContainerRuntime::default();
        }
        bounded_runtime(
            &self.last_runtime,
            RUNTIME_DETECT_TIMEOUT,
            self.detect_runtime(),
        )
        .await
    }

    /// The questions themselves; [`Executor::container_runtime`] bounds them.
    async fn detect_runtime(&self) -> facts::ContainerRuntime {
        let Some(docker) = &self.docker else {
            return facts::ContainerRuntime::default();
        };
        // Podman first, by its ping: its `/version` and `/info` take seconds.
        if let Some(socket) = self.socket.as_deref() {
            if let Some(version) = libpod::ping_version(socket).await {
                return facts::ContainerRuntime {
                    name: "podman".to_string(),
                    version,
                    rootless: facts::podman_rootless(socket),
                    unknown: String::new(),
                };
            }
        }
        // Docker answers both at once and quickly.
        let (version, info) = tokio::join!(docker.version(), docker.info());
        let version = match version {
            Ok(version) => version,
            Err(error) => {
                tracing::debug!(%error, "the daemon did not answer version()");
                return facts::ContainerRuntime::default();
            }
        };
        let components: Vec<String> = version
            .components
            .unwrap_or_default()
            .into_iter()
            .map(|component| component.name)
            .collect();
        let names: Vec<&str> = components.iter().map(String::as_str).collect();
        let rootless = match info {
            Ok(info) => {
                let options = info.security_options.unwrap_or_default();
                let options: Vec<&str> = options.iter().map(String::as_str).collect();
                facts::rootless_from_security_options(&options)
            }
            Err(error) => {
                tracing::debug!(%error, "the daemon did not answer info()");
                false
            }
        };
        facts::ContainerRuntime {
            name: facts::runtime_from_components(true, &names).to_string(),
            version: version.version.unwrap_or_default(),
            rootless,
            unknown: String::new(),
        }
    }

    /// What the node-local runtime checks need from the daemon client: which
    /// runtime answered, and for Docker what `info` says (the data root and
    /// the registered runtimes). Podman is never asked `/info` (#211).
    async fn observe_runtime(&self, wanted: bool) -> checks::runtime::Observed {
        let cdi_devices = facts::cdi_devices();
        let daemon = async {
            let runtime = self.container_runtime().await;
            let docker = match (&self.docker, runtime.name.as_str()) {
                (Some(docker), "docker") => docker.info().await.ok().map(|info| {
                    let mut runtimes: Vec<String> =
                        info.runtimes.unwrap_or_default().into_keys().collect();
                    runtimes.sort();
                    checks::runtime::DockerInfo {
                        server_version: info.server_version.unwrap_or_default(),
                        root_dir: info.docker_root_dir.unwrap_or_default(),
                        runtimes,
                    }
                }),
                _ => None,
            };
            checks::runtime::Observed {
                name: runtime.name,
                version: runtime.version,
                rootless: runtime.rootless,
                cdi_devices: cdi_devices.clone(),
                docker,
                timed_out: false,
            }
        };
        checks::runtime::observe(
            wanted,
            daemon,
            cdi_devices.clone(),
            checks::runtime::DAEMON_TIMEOUT,
        )
        .await
    }

    /// Describe this machine, including whatever its daemon says about itself.
    pub async fn collect_facts(&self) -> NodeFacts {
        // Read before awaiting runtime detection, which can take seconds: the
        // reading's age is the age at the time it is asked for.
        let outbound = self.current_reading();
        let runtime = self.container_runtime().await;
        let mut facts = facts::collect(runtime.version.clone(), runtime);
        facts.outbound = outbound;
        facts.helper_units = self.helper.units_for_facts();
        facts
    }

    /// Run one command and return its outcome as payload. Never fails.
    pub async fn execute(&self, command: Command, context: CommandContext) -> CommandResult {
        let id = command.command_id.clone();
        let Some(op) = command.op else {
            return failure(id, UNKNOWN_OP, NO_OP_TEXT);
        };
        if self.is_stale(command.epoch) {
            return failure(
                id,
                STALE_EPOCH,
                format!(
                    "command epoch {} is older than {}; a newer control plane \
                     has taken over",
                    command.epoch,
                    self.epoch()
                ),
            );
        }
        if let Err(error) = self.note_epoch(command.epoch).await {
            // Acting on an epoch that cannot be remembered would let a restart
            // forget it, so the command is refused instead.
            return failure(
                id,
                EPOCH_PERSIST,
                format!("cannot persist command epoch {}: {error}", command.epoch),
            );
        }
        self.dispatch(id, op, context).await
    }

    /// The Docker daemon, or a failure naming its absence.
    ///
    /// A node with no daemon answers every container operation with the same
    /// definite failure rather than falling over: the control plane learns
    /// "this node cannot do that" instead of "this node is gone", and those
    /// are very different instructions.
    fn docker(&self) -> DockerResult<&bollard::Docker> {
        self.docker.as_ref().ok_or_else(|| {
            OpError::new(
                "RuntimeError",
                "Cannot connect to the Docker daemon on this node",
            )
        })
    }

    /// Every operation the protocol carries, written out.
    ///
    /// Exhaustively, and deliberately not with a catch-all arm: adding an
    /// operation to `agent.proto` then fails to compile here rather than
    /// silently answering "unknown operation" on a node in the field.
    async fn dispatch(
        &self,
        id: String,
        op: command::Op,
        context: CommandContext,
    ) -> CommandResult {
        use command::Op;
        use command_result::Outcome;

        // Every arm resolves to one outcome. The `?`-free shape is on purpose:
        // an operation that fails must still produce a `CommandResult`, so the
        // error is converted here rather than propagated out of `execute`.
        macro_rules! ok {
            ($outcome:expr) => {
                CommandResult {
                    command_id: id,
                    outcome: Some($outcome),
                }
            };
        }
        macro_rules! attempt {
            ($result:expr) => {
                match $result {
                    Ok(value) => value,
                    Err(error) => return failure(id, &error.kind, error.message),
                }
            };
        }
        // Run a synchronous, potentially-blocking operation off the runtime.
        //
        // `nvidia-smi`, `df`, `nmcli`, an install's `tar`, a snapshot walk —
        // each can block for seconds (a wedged driver, a stuck mount) while
        // holding the worker this task runs on. `/sse/metrics` polls every
        // node's stats every few seconds, so an inline block here starves the
        // read loop and heartbeat until a live node reads "unreachable".
        // `spawn_blocking` moves the work to the blocking pool; a join error
        // (a panic, or runtime shutdown) becomes a definite `CommandFailure`,
        // never a panic escaping `execute`.
        macro_rules! blocking {
            ($work:expr) => {
                match tokio::task::spawn_blocking(move || $work).await {
                    Ok(value) => value,
                    Err(error) => {
                        return failure(
                            id,
                            "NativeRuntimeError",
                            format!("a node operation did not complete: {error}"),
                        )
                    }
                }
            };
        }

        if cfg!(target_os = "macos") {
            if let Some(what) = linux_only(&op) {
                return failure(id, UNSUPPORTED, not_on_a_mac(what));
            }
        } else if mac_only(&op) {
            return failure(
                id,
                UNSUPPORTED,
                "running an engine outside a container needs macOS",
            );
        }
        // Asked of launchd, so before the daemon is looked for.
        let op = match op {
            Op::RunNative(req) => {
                let info = attempt!(blocking!(
                    native::Jobs::of_this_user().and_then(|jobs| native::run(&jobs, req))
                ));
                return ok!(Outcome::Container(ContainerRef {
                    found: true,
                    container: Some(info),
                }));
            }
            Op::StopNative(req) => {
                let jobs = attempt!(native::Jobs::of_this_user());
                let value = blocking!(native::stop(&jobs, &req.name));
                return ok!(Outcome::Boolean(crate::proto::BoolValue { value }));
            }
            Op::GetNativeStatus(req) => {
                let jobs = attempt!(native::Jobs::of_this_user());
                let status = blocking!(native::status(&jobs, &req.name));
                return ok!(Outcome::Status(status));
            }
            Op::GetNativeLogs(req) => {
                let jobs = attempt!(native::Jobs::of_this_user());
                let value = attempt!(blocking!(native::logs(&jobs, &req.name, req.tail)));
                return ok!(Outcome::Text(StringValue { value }));
            }
            Op::FetchArtifact(req) => {
                let store = attempt!(artifacts::Store::of_this_user());
                let progress = snapshot_progress(req.want_progress, context.progress);
                let there = attempt!(artifacts::fetch(store, req, context.cancel, progress).await);
                return ok!(Outcome::Artifact(there));
            }
            Op::GetArtifact(req) if req.name == apple_model::NAME => {
                let reason = blocking!(apple_model::unavailable());
                return ok!(Outcome::Artifact(crate::proto::ArtifactRef {
                    present: reason.is_none(),
                    path: match reason {
                        None => apple_model::NAME.into(),
                        Some(_) => String::new(),
                    },
                    reason: reason.unwrap_or_default(),
                }));
            }
            Op::GetArtifact(req) => {
                let store = attempt!(artifacts::Store::of_this_user());
                let there = attempt!(artifacts::get(&store, &req.name, &req.sha256, &req.entry));
                return ok!(Outcome::Artifact(there));
            }
            Op::ListNative(req) => {
                let jobs = attempt!(native::Jobs::of_this_user());
                let wanted: BTreeMap<String, String> = req.labels.into_iter().collect();
                let containers = attempt!(blocking!(native::list(&jobs, &wanted)));
                return ok!(Outcome::Containers(ContainerList { containers }));
            }
            other => other,
        };

        let docker = match self.docker() {
            Ok(docker) => docker,
            Err(error) => {
                // `get_facts` is the one thing a node with no daemon can still
                // answer, and it is how an operator finds out *why* the node
                // is useless. Answering it needs no daemon, so it is answered.
                //
                // Matched by value (the `Err` arm always returns, so `op` is
                // untouched on the path that reaches the main match below), and
                // every blocking arm goes through `blocking!` so a hung probe
                // on a daemonless node still cannot pin a worker.
                match op {
                    Op::GetFacts(_) => {
                        return ok!(Outcome::Facts(self.collect_facts().await));
                    }
                    // Hardware and disk are readable without a daemon, and a
                    // node whose Docker is down is exactly when an operator
                    // wants to see its GPU and its free space.
                    Op::GetNodeStats(req) => {
                        let paths = self.helper.paths().clone();
                        let stats = blocking!(stats::collect_with_stalls(&req, &paths));
                        return ok!(Outcome::Stats(stats));
                    }
                    Op::SetMemoryGuard(req) => {
                        let fact = attempt!(blocking!(set_memory_guard(&req)));
                        return ok!(Outcome::MemoryGuard(fact));
                    }
                    Op::DownloadSnapshot(req) => {
                        let done = attempt!(self.download_snapshot(req, context).await);
                        return ok!(Outcome::SnapshotTransfer(done));
                    }
                    Op::ServeSnapshot(req) => {
                        let identity = attempt!(self.serving_identity());
                        let served = attempt!(self.serves.start(&req, identity).await);
                        return ok!(Outcome::SnapshotServed(served));
                    }
                    Op::StopServe(req) => {
                        let stopped = self.serves.stop(&req.serve_id).await;
                        return ok!(Outcome::Boolean(crate::proto::BoolValue { value: stopped }));
                    }
                    Op::ListSnapshot(req) => {
                        let listing = attempt!(blocking!(snapshots::list(&req)));
                        return ok!(Outcome::Snapshot(listing));
                    }
                    Op::RemoveSnapshot(req) => {
                        let removal = attempt!(blocking!(snapshots::remove(&req)));
                        return ok!(Outcome::Removal(removal));
                    }
                    Op::PruneSnapshot(req) => {
                        let pruning = attempt!(blocking!(snapshots::prune(&req)));
                        return ok!(Outcome::SnapshotPruning(pruning));
                    }
                    Op::TerminateProcess(req) => {
                        let termination = blocking!(processes::terminate(&req));
                        return ok!(Outcome::Termination(termination));
                    }
                    Op::ConfigureFabric(req) => {
                        let paths = self.helper.paths().clone();
                        let result = attempt!(blocking!(fabric::configure(&req, &paths)));
                        return ok!(Outcome::Fabric(result));
                    }
                    Op::InstallBundle(req) => {
                        let installed = attempt!(blocking!(selfupdate::install(&req)));
                        return ok!(Outcome::BundleInstalled(installed));
                    }
                    Op::Diagnose(req) => {
                        let diagnosis = blocking!(checks::diagnose_node(&req));
                        return ok!(Outcome::Diagnosis(diagnosis));
                    }
                    // The node-local checks read files and exec by argv; none of
                    // them needs the daemon, and a node whose daemon is down is
                    // exactly when an operator asks what is wrong with it.
                    Op::CheckNode(req) => {
                        let observed = self
                            .observe_runtime(req.checks.iter().any(|c| c == "runtime"))
                            .await;
                        let checked =
                            blocking!(checks::run(&req, &observed, &checks::host::Host::real()));
                        return ok!(Outcome::NodeChecks(checked));
                    }
                    Op::ScanCache(req) => {
                        let scan = blocking!(cache::scan(&req));
                        return ok!(Outcome::CacheScan(scan));
                    }
                    Op::CleanCache(req) => {
                        let cleaned = blocking!(cache::clean(&req));
                        return ok!(Outcome::CacheClean(cleaned));
                    }
                    Op::GetHostEvents(req) => {
                        let hub = self.host_events.clone();
                        let events = blocking!(hub.poll(&req));
                        return ok!(Outcome::HostEvents(events));
                    }
                    Op::CompactMemory(req) => {
                        let paths = self.helper.paths().clone();
                        let compaction = blocking!(memory::compact(&req, &paths));
                        return ok!(Outcome::MemoryCompaction(compaction));
                    }
                    Op::InvokeHelper(req) => {
                        let paths = self.helper.paths().clone();
                        let answer = attempt!(blocking!(helper::invoke(&paths, &req)));
                        return ok!(Outcome::HelperAnswer(answer));
                    }
                    Op::GetHelperStatus(_) => {
                        let paths = self.helper.paths().clone();
                        let status = blocking!(helper::status(&paths));
                        self.helper.store(&status);
                        return ok!(Outcome::HelperStatus(status));
                    }
                    Op::ProbeOutbound(req) if req.stop => {
                        self.stop_outbound();
                        return ok!(Outcome::Outbound(crate::proto::OutboundReach::default()));
                    }
                    Op::ProbeOutbound(req) => {
                        let reach = self
                            .probe_outbound(req.hf_endpoints, req.registries, req.periodic)
                            .await;
                        return ok!(Outcome::Outbound(reach));
                    }
                    _ => {}
                }
                if cfg!(target_os = "macos") {
                    return failure(id, UNSUPPORTED, not_on_a_mac("running containers"));
                }
                return failure(id, &error.kind, error.message);
            }
        };

        match op {
            Op::GetFacts(_) => ok!(Outcome::Facts(self.collect_facts().await)),

            // The operations that need no Docker daemon: they read this
            // machine's own hardware and its own disk, empty its caches, or
            // signal one of its processes. They are reached above only when a
            // daemon *is*
            // present, which is the wrong gate for them — see the `docker`
            // binding, which lets `GetFacts` through for exactly this reason.
            Op::GetNodeStats(req) => {
                let paths = self.helper.paths().clone();
                let stats = blocking!(stats::collect_with_stalls(&req, &paths));
                ok!(Outcome::Stats(stats))
            }
            Op::DownloadSnapshot(req) => {
                let done = attempt!(self.download_snapshot(req, context).await);
                ok!(Outcome::SnapshotTransfer(done))
            }
            Op::ServeSnapshot(req) => {
                let identity = attempt!(self.serving_identity());
                let served = attempt!(self.serves.start(&req, identity).await);
                ok!(Outcome::SnapshotServed(served))
            }
            Op::StopServe(req) => {
                let stopped = self.serves.stop(&req.serve_id).await;
                ok!(Outcome::Boolean(crate::proto::BoolValue { value: stopped }))
            }
            Op::ListSnapshot(req) => {
                let listing = attempt!(blocking!(snapshots::list(&req)));
                ok!(Outcome::Snapshot(listing))
            }
            Op::RemoveSnapshot(req) => {
                let removal = attempt!(blocking!(snapshots::remove(&req)));
                ok!(Outcome::Removal(removal))
            }
            Op::PruneSnapshot(req) => {
                let pruning = attempt!(blocking!(snapshots::prune(&req)));
                ok!(Outcome::SnapshotPruning(pruning))
            }
            Op::TerminateProcess(req) => {
                let termination = blocking!(processes::terminate(&req));
                ok!(Outcome::Termination(termination))
            }
            Op::ConfigureFabric(req) => {
                let paths = self.helper.paths().clone();
                let result = attempt!(blocking!(fabric::configure(&req, &paths)));
                ok!(Outcome::Fabric(result))
            }
            Op::InstallBundle(req) => {
                let installed = attempt!(blocking!(selfupdate::install(&req)));
                ok!(Outcome::BundleInstalled(installed))
            }
            Op::Diagnose(req) => {
                let diagnosis = blocking!(checks::diagnose_node(&req));
                ok!(Outcome::Diagnosis(diagnosis))
            }
            Op::CheckNode(req) => {
                let observed = self
                    .observe_runtime(req.checks.iter().any(|c| c == "runtime"))
                    .await;
                let checked = blocking!(checks::run(&req, &observed, &checks::host::Host::real()));
                ok!(Outcome::NodeChecks(checked))
            }
            Op::ScanCache(req) => {
                let scan = blocking!(cache::scan(&req));
                ok!(Outcome::CacheScan(scan))
            }
            Op::CleanCache(req) => {
                let cleaned = blocking!(cache::clean(&req));
                ok!(Outcome::CacheClean(cleaned))
            }
            Op::SetMemoryGuard(req) => {
                let fact = attempt!(blocking!(set_memory_guard(&req)));
                ok!(Outcome::MemoryGuard(fact))
            }
            Op::GetHostEvents(req) => {
                let hub = self.host_events.clone();
                let events = blocking!(hub.poll(&req));
                ok!(Outcome::HostEvents(events))
            }
            Op::CompactMemory(req) => {
                let paths = self.helper.paths().clone();
                let compaction = blocking!(memory::compact(&req, &paths));
                ok!(Outcome::MemoryCompaction(compaction))
            }
            Op::InvokeHelper(req) => {
                let paths = self.helper.paths().clone();
                let answer = attempt!(blocking!(helper::invoke(&paths, &req)));
                ok!(Outcome::HelperAnswer(answer))
            }
            Op::GetHelperStatus(_) => {
                let paths = self.helper.paths().clone();
                let status = blocking!(helper::status(&paths));
                self.helper.store(&status);
                ok!(Outcome::HelperStatus(status))
            }
            Op::ProbeOutbound(req) if req.stop => {
                self.stop_outbound();
                ok!(Outcome::Outbound(crate::proto::OutboundReach::default()))
            }
            Op::ProbeOutbound(req) => {
                let reach = self
                    .probe_outbound(req.hf_endpoints, req.registries, req.periodic)
                    .await;
                ok!(Outcome::Outbound(reach))
            }

            Op::RunContainer(req) => {
                let via = attempt!(self.create_via().await);
                let info = attempt!(containers::run_container(docker, req, via).await);
                ok!(Outcome::Container(ContainerRef {
                    found: true,
                    container: Some(info),
                }))
            }
            Op::EnsureDirectories(req) => {
                ok!(Outcome::Strings(StringList {
                    values: ensure_directories(&req.paths),
                }))
            }
            Op::StopContainer(req) => {
                let gone = containers::stop_container(docker, &req.name, req.timeout).await;
                ok!(Outcome::Boolean(crate::proto::BoolValue { value: gone }))
            }
            Op::GetContainerStatus(req) => {
                ok!(Outcome::Status(
                    containers::get_container_status(docker, &req.name).await
                ))
            }
            Op::ProbeServeProcess(req) => ok!(Outcome::ServeProbe(
                containers::probe_serve_process(docker, &req.container, &req.patterns).await
            )),
            Op::ExecInContainer(req) => {
                let command = req
                    .command
                    .as_ref()
                    .and_then(decode_cmd)
                    .unwrap_or_default();
                let outcome = attempt!(
                    containers::exec_in_container(
                        docker,
                        &req.container,
                        command,
                        req.detach.unwrap_or(false),
                        req.user.as_deref(),
                    )
                    .await
                );
                ok!(Outcome::Exec(outcome))
            }
            Op::CopyToContainer(req) => {
                let copied = attempt!(
                    copy::copy_file(
                        docker,
                        &req.container,
                        &req.remote_path,
                        &req.content,
                        req.mode,
                    )
                    .await
                );
                ok!(Outcome::Boolean(crate::proto::BoolValue { value: copied }))
            }
            Op::CopyDirToContainer(req) => {
                let copied = attempt!(
                    copy::copy_dir(docker, &req.container, &req.remote_path, &req.tar_gz).await
                );
                ok!(Outcome::Boolean(crate::proto::BoolValue { value: copied }))
            }
            Op::GetLogs(req) => {
                let text = attempt!(containers::get_logs(docker, &req.name, req.tail).await);
                ok!(Outcome::Text(StringValue { value: text }))
            }
            Op::ListManagedContainers(req) => {
                let wanted: BTreeMap<String, String> = req.labels.into_iter().collect();
                let found = attempt!(containers::list_managed(docker, &wanted).await);
                ok!(Outcome::Containers(ContainerList { containers: found }))
            }
            Op::GetContainerByDeployment(req) => {
                let found = attempt!(containers::by_deployment(docker, &req.deployment).await);
                ok!(Outcome::Container(match found {
                    Some(container) => ContainerRef {
                        found: true,
                        container: Some(container),
                    },
                    None => ContainerRef::default(),
                }))
            }
            Op::GetContainerByRecipe(req) => {
                let found = attempt!(containers::by_recipe(docker, &req.recipe).await);
                ok!(Outcome::Containers(ContainerList { containers: found }))
            }
            Op::RunNative(_)
            | Op::StopNative(_)
            | Op::GetNativeStatus(_)
            | Op::GetNativeLogs(_)
            | Op::ListNative(_)
            | Op::FetchArtifact(_)
            | Op::GetArtifact(_) => failure(id, "NativeRuntimeError", "answered before this"),
            Op::ImageExists(req) => {
                let present = images::image_exists(docker, &req.r#ref).await;
                ok!(Outcome::Boolean(crate::proto::BoolValue { value: present }))
            }
            Op::ImageInfo(req) => {
                ok!(Outcome::Image(
                    match images::image_info(docker, &req.r#ref).await {
                        Some(image) => ImageRef {
                            found: true,
                            image: Some(image),
                        },
                        None => ImageRef::default(),
                    }
                ))
            }
            Op::ListImages(_) => {
                let found = attempt!(images::list_images(docker).await);
                ok!(Outcome::Images(ImageList { images: found }))
            }
            Op::PullImage(req) => {
                let sink = req.want_progress.then_some(context.progress).flatten();
                // Held until the pull returns; dropping it closes the port.
                let _relay = match req.relay.as_deref().filter(|r| !r.trim().is_empty()) {
                    Some(upstream) => {
                        Some(attempt!(images::open_relay(&req.r#ref, upstream).await))
                    }
                    None => None,
                };
                let outcome = attempt!(
                    images::pull_image(
                        docker,
                        &req.r#ref,
                        req.interval,
                        req.stall_timeout,
                        Arc::clone(&context.cancel),
                        sink.map(|sink| move |pull: PullProgress| sink.send(pull)),
                    )
                    .await
                );
                ok!(Outcome::Pull(outcome))
            }
            Op::RemoveImage(req) => {
                let removed = attempt!(
                    images::remove_image(docker, &req.r#ref, req.force.unwrap_or(false)).await
                );
                ok!(Outcome::Boolean(crate::proto::BoolValue { value: removed }))
            }
        }
    }
}

/// `mkdir -p` every path. Returns the ones that failed.
///
/// Bind-mount sources have to exist before the container does, or the daemon
/// invents them **owned by root** — and every path passed here is one of the
/// login user's caches, so a directory created too late is how
/// `~/.cache/huggingface` becomes unwritable and every later model copy fails.
///
/// A failure is *reported*, not raised: the caller treats it as a warning
/// because Docker will still start the container.
fn ensure_directories(paths: &[String]) -> Vec<String> {
    let mut failed = Vec::new();
    for raw in paths {
        let path = raw.trim();
        if path.is_empty() {
            continue;
        }
        if let Err(error) = std::fs::create_dir_all(path) {
            tracing::warn!(%path, %error, "could not create a bind-mount source");
            failed.push(path.to_string());
        }
    }
    failed
}

/// The failure type of an operation this node's system does not have, as
/// opposed to one that was tried and failed.
pub const UNSUPPORTED: &str = "Unsupported";

fn not_on_a_mac(what: &str) -> String {
    format!("{what} needs Linux; this node runs macOS")
}

/// Take `mode` as the memory guard's, and say what the guard is doing.
fn set_memory_guard(req: &crate::proto::SetMemoryGuard) -> DockerResult<crate::proto::MemoryGuard> {
    let guard = guard::global()
        .ok_or_else(|| OpError::new("RuntimeError", "this agent's memory guard is not running"))?;
    guard
        .set_mode(&req.mode)
        .map_err(|why| OpError::new("RuntimeError", why))?;
    if req.loading_known {
        guard.set_loading(&req.loading_deployments);
    }
    Ok(guard.fact(None))
}

/// What `op` does that only Linux has. Pure.
fn linux_only(op: &command::Op) -> Option<&'static str> {
    use command::Op;
    match op {
        Op::ConfigureFabric(_) => Some("configuring the ConnectX fabric"),
        _ => None,
    }
}

/// Where a download's progress goes, when the caller asked for it.
fn snapshot_progress(wanted: bool, sink: Option<ProgressSink>) -> Option<download::ProgressFn> {
    wanted.then_some(sink).flatten().map(|sink| {
        let sink = Arc::new(sink);
        Arc::new(move |p| sink.send_snapshot(p)) as download::ProgressFn
    })
}

/// Whether `op` is one of a Mac's own runs. Pure.
fn mac_only(op: &command::Op) -> bool {
    use command::Op;
    matches!(
        op,
        Op::RunNative(_)
            | Op::StopNative(_)
            | Op::GetNativeStatus(_)
            | Op::GetNativeLogs(_)
            | Op::ListNative(_)
            | Op::FetchArtifact(_)
            | Op::GetArtifact(_)
    )
}

/// A definite failure, which is a *reachable* node saying no.
pub fn failure(id: String, kind: &str, message: impl Into<String>) -> CommandResult {
    CommandResult {
        command_id: id,
        outcome: Some(command_result::Outcome::Failure(CommandFailure {
            r#type: kind.to_string(),
            message: message.into(),
        })),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use command::Op;

    fn docker_runtime() -> facts::ContainerRuntime {
        facts::ContainerRuntime {
            name: "docker".into(),
            version: "27.0".into(),
            rootless: false,
            unknown: String::new(),
        }
    }

    #[tokio::test]
    async fn a_daemon_that_never_answers_keeps_the_last_known_runtime_and_does_not_hold_the_caller()
    {
        let last = std::sync::Mutex::new(None);
        let limit = std::time::Duration::from_millis(100);
        let first = bounded_runtime(&last, limit, async { docker_runtime() }).await;
        assert_eq!(first.name, "docker");
        let started = std::time::Instant::now();
        let wedged = bounded_runtime(&last, limit, std::future::pending()).await;
        assert!(started.elapsed() < std::time::Duration::from_secs(2));
        assert_eq!(wedged.name, "docker", "the last answer is kept");
        assert!(
            wedged.unknown.contains("did not answer"),
            "and said to be old"
        );
        assert!(first.unknown.is_empty());
        // A daemon that answers "nothing here" is reported, not papered over.
        let stopped =
            bounded_runtime(&last, limit, async { facts::ContainerRuntime::default() }).await;
        assert!(stopped.name.is_empty() && stopped.unknown.is_empty());
        // Never answered at all: unknown, not invented.
        let fresh = std::sync::Mutex::new(None);
        let none = bounded_runtime(&fresh, limit, std::future::pending()).await;
        // Empty, and said to be unknown: not the same as "none installed".
        assert!(none.name.is_empty() && !none.unknown.is_empty());
    }

    #[test]
    fn what_only_linux_has_is_named_and_the_rest_is_not() {
        assert!(linux_only(&Op::ConfigureFabric(Default::default())).is_some());
        // A Mac's helper answers these (#532).
        assert_eq!(linux_only(&Op::CompactMemory(Default::default())), None);
        assert_eq!(linux_only(&Op::InvokeHelper(Default::default())), None);
        assert_eq!(linux_only(&Op::GetHelperStatus(Default::default())), None);
        assert_eq!(linux_only(&Op::GetNodeStats(Default::default())), None);
        assert_eq!(linux_only(&Op::ListSnapshot(Default::default())), None);
        assert!(mac_only(&Op::RunNative(Default::default())));
        assert!(mac_only(&Op::FetchArtifact(Default::default())));
        assert!(mac_only(&Op::GetArtifact(Default::default())));
        assert!(!mac_only(&Op::RunContainer(Default::default())));
    }
}
