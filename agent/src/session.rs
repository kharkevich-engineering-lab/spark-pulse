//! One node's agent: dial the control plane, hold one stream, redial.
//!
//! **The agent dials out.** The control plane therefore listens on exactly one
//! inbound port rather than one per node, identity is authenticated once per
//! connection, and — the part that matters — heartbeat liveness and
//! command-channel liveness become the same fact. There is no separate probe
//! that can disagree with the thing it is probing.
//!
//! Three loops share the stream and exactly one of them writes to it. gRPC
//! forbids concurrent writes, so every outbound message goes through one
//! channel and one writer drains it; the heartbeat, a command result and a
//! progress event cannot interleave halfway through a frame.
//!
//! **A command that is interrupted sends nothing.** If the stream drops while
//! an operation is in flight, no result is written — which is exactly right.
//! The caller learns "unreachable, outcome unknown" rather than a failure we
//! would be inventing, and a rank whose node went quiet keeps its GPU and its
//! ports until an agent confirms otherwise.

use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use anyhow::{Context, Result};
use rand::Rng;
use tokio::sync::mpsc;
use tokio_stream::wrappers::ReceiverStream;
use tonic::transport::{Certificate, Channel, ClientTlsConfig, Identity as TlsIdentity};

use crate::endpoints::{self, EndpointBook, Hint};
use crate::executor::{CommandContext, Executor, ProgressSink};
use crate::identity::AgentIdentity;
use crate::proto::agent_message::Body as AgentBody;
use crate::proto::control_message::Body as ControlBody;
use crate::proto::node_session_client::NodeSessionClient;
use crate::proto::{AgentMessage, Command, Heartbeat, Hello};
use crate::tasks;

/// How often the agent reports in. The hub calls a node *suspect* at 15s and
/// *unknown* at 60s, so this is comfortably inside both.
pub const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(5);

/// Reconnect backoff. Jittered on use, so a rack of Sparks that lost the
/// control plane together does not come back in lockstep and knock it over
/// again the moment it returns.
const RECONNECT_MIN: Duration = Duration::from_secs(1);
const RECONNECT_MAX: Duration = Duration::from_secs(15);

/// The slowest redial. `SPARK_PULSE_AGENT_RECONNECT_MAX_MS` overrides it: a
/// test knob, so the tests of a refusal's backoff take seconds, not minutes.
fn reconnect_max() -> Duration {
    std::env::var("SPARK_PULSE_AGENT_RECONNECT_MAX_MS")
        .ok()
        .and_then(|ms| ms.parse::<u64>().ok())
        .map(Duration::from_millis)
        .unwrap_or(RECONNECT_MAX)
}

/// This control plane is older than one the node has already obeyed: the
/// node's Welcome check refused it, or the control plane refused the node's
/// `known_epoch`. Retrying faster than the slowest backoff cannot help.
#[derive(Debug)]
pub struct EpochRefused(pub String);

impl std::fmt::Display for EpochRefused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for EpochRefused {}

/// The `Welcome` names a cluster other than the one this node's identity was
/// confirmed for. Not a flapping network either: the slowest backoff holds.
#[derive(Debug)]
pub struct ClusterRefused(pub String);

impl std::fmt::Display for ClusterRefused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ClusterRefused {}

/// The control plane that answered is not the leader. Carries the hint; the
/// dial loop decides what to do with it (`EndpointBook::hint`).
#[derive(Debug)]
pub struct NotLeaderRefused {
    pub hint: Hint,
}

impl std::fmt::Display for NotLeaderRefused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "not the leader (leader {:?}, term {})",
            self.hint.leader, self.hint.term
        )
    }
}

impl std::error::Error for NotLeaderRefused {}

fn is_epoch_refusal(status: &tonic::Status) -> bool {
    status.code() == tonic::Code::FailedPrecondition && status.message().contains("epoch")
}

/// A refusal from the control plane, typed when it is about the epoch.
fn refusal(status: &tonic::Status) -> anyhow::Error {
    if is_epoch_refusal(status) {
        return EpochRefused(status.message().to_string()).into();
    }
    anyhow::anyhow!(
        "the control plane refused the session: {}",
        status.message()
    )
}

/// Where an identity stands on a control plane, as its session answer says.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Standing {
    /// Welcomed (or named a leader): the ledger accepts it.
    Accepted,
    /// Enrolled, not yet admitted by an operator.
    Awaiting,
    /// The control plane has no record of it (removed).
    Unknown,
    /// Refused, with the reason (denied).
    Denied(String),
    /// The certificate is expired or the TLS handshake rejected it: the
    /// identity cannot be used, which is not a network failure.
    Expired(String),
    /// Could not be asked; not a verdict.
    Unreachable(String),
}

impl Standing {
    /// The one word the installer reads.
    pub fn word(&self) -> &'static str {
        match self {
            Standing::Accepted => "accepted",
            Standing::Awaiting => "awaiting",
            Standing::Unknown => "unknown",
            Standing::Denied(_) => "denied",
            Standing::Expired(_) => "expired",
            Standing::Unreachable(_) => "unreachable",
        }
    }

    fn of_status(status: &tonic::Status) -> Self {
        if is_epoch_refusal(status) {
            // The identity was authorized; only the term is behind.
            return Standing::Accepted;
        }
        if status.code() == tonic::Code::PermissionDenied {
            // The ledger's own verdict travels as a stable code; a refusal
            // without one (a claimed id that is not the certificate's, a
            // control plane that predates the code) is not a standing.
            let code = status
                .metadata()
                .get("x-spark-pulse-standing")
                .and_then(|value| value.to_str().ok());
            return match code {
                Some("awaiting") => Standing::Awaiting,
                Some("not-enrolled") => Standing::Unknown,
                Some("denied") => Standing::Denied(status.message().to_string()),
                _ => Standing::Unreachable(status.to_string()),
            };
        }
        // A TLS alert arrives as the *source* of the status (hyper, then
        // rustls), not in its message: walk the whole chain.
        Standing::of_failure(error_chain(status))
    }

    /// A transport failure: a certificate the TLS layer refused is `Expired`,
    /// anything else could not be asked.
    fn of_failure(text: String) -> Self {
        // Only the node's *own* certificate having expired is a verdict: the
        // rustls alert, or the words. A server certificate that is not valid
        // for the name, an unknown issuer and every connect error say nothing
        // about this identity, and the installer keeps it then.
        let lower = text.to_lowercase();
        if lower.contains("certificateexpired") || lower.contains("certificate expired") {
            Standing::Expired(text)
        } else {
            Standing::Unreachable(text)
        }
    }
}

/// Outbound queue depth. Deep enough that a burst of pull-progress events
/// never blocks the executor, shallow enough that a stalled stream is noticed
/// rather than buffered indefinitely.
const OUTBOX_DEPTH: usize = 256;

/// The largest message either side will encode or decode. **Must equal
/// `spark_pulse.agent.keepalive.MAX_MESSAGE_BYTES`**, which the control plane
/// configures its own server with.
///
/// tonic's default decode limit is 4 MiB, and nothing said so. A
/// `CopyDirToContainer` carrying a directory of mods is well inside the 64 MiB
/// the protocol was designed around and well outside 4 MiB, so the node
/// refused it — as a decode error on a command the control plane had every
/// reason to believe was deliverable.
pub const MAX_MESSAGE_BYTES: usize = 64 * 1024 * 1024;

/// How often an idle agent pings the control plane, and how long it waits for
/// an answer. **Must match `spark_pulse.agent.keepalive`**: that module's
/// invariant is that the server's minimum ping interval (5s) stays below this,
/// or the server answers with `ENHANCE_YOUR_CALM` and HTTP/2 tells the client
/// to silently double its interval — detection then gets slower every time it
/// happens, over hours, with nothing in any log saying so.
const KEEPALIVE_INTERVAL: Duration = Duration::from_secs(10);
const KEEPALIVE_TIMEOUT: Duration = Duration::from_secs(5);

/// A command that is running, and the flag its operation polls to be told to
/// stop. Mirrors the Python agent's `cancel()` callable exactly.
type CancelFlag = Arc<AtomicBool>;

/// Lock a `Mutex`, recovering the guard rather than propagating poison.
///
/// A `std::sync::Mutex` poisons on any panic while held, and every later
/// `.lock()` then panics too — for the identity lock that is every dial and
/// every renewal, for the running-commands lock that is every heartbeat and
/// every cancel, so one panic anywhere under the lock would cascade into every
/// task that ever touches it again, session-wide. The data itself is never
/// corrupted by a panic (`Mutex` isn't `catch_unwind`-aware of what the
/// invariant it protects is, only that a panic happened), so recovering it is
/// the same choice a non-poisoning mutex makes by default.
fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

pub struct Agent {
    /// One identity for the session and the renewal task, so every save writes
    /// the whole current state (cluster fields and renewed key and certificate
    /// together) and none can overwrite another's.
    identity: Arc<Mutex<AgentIdentity>>,
    /// Where to dial, and in what order (#281).
    endpoints: Mutex<EndpointBook>,
    executor: Arc<Executor>,
    heartbeat_interval: Duration,
    running: Arc<Mutex<HashMap<String, CancelFlag>>>,
    node_id: String,
}

impl Agent {
    /// `control` is `--control`: one address or a comma-separated list. It is
    /// merged with the list the identity already holds.
    pub fn new(identity: AgentIdentity, control: String, executor: Arc<Executor>) -> Self {
        let book = EndpointBook::new(
            &identity.meta.control_endpoints,
            endpoints::parse_list(&control),
        );
        Self {
            node_id: identity.meta.node_id.clone(),
            endpoints: Mutex::new(book),
            identity: Arc::new(Mutex::new(identity)),
            executor,
            heartbeat_interval: HEARTBEAT_INTERVAL,
            running: Arc::new(Mutex::new(HashMap::new())),
        }
    }

    pub fn with_heartbeat_interval(mut self, interval: Duration) -> Self {
        self.heartbeat_interval = interval;
        self
    }

    pub fn node_id(&self) -> &str {
        &self.node_id
    }

    /// Ask the control plane where this identity stands, with one Hello and
    /// the first answer (the installer's question when a node that already
    /// holds an identity is given a new join command). Dials each target in
    /// order; only a target that could not be asked moves on to the next.
    pub async fn standing(&self, targets: &[String]) -> Standing {
        // The certificate's own end date, read locally: a TLS 1.3 alert for
        // an expired client certificate comes after the handshake and is not
        // always surfaced, and an identity that has lapsed cannot connect
        // whatever the control plane thinks of it.
        let (recorded, pem) = {
            let held = lock(&self.identity);
            (held.meta.not_after, held.certificate_pem.clone())
        };
        let own = crate::identity::certificate_not_after(&pem).ok();
        let ended = [own.map(|t| t as f64), (recorded > 0.0).then_some(recorded)]
            .into_iter()
            .flatten()
            .fold(f64::INFINITY, f64::min);
        if ended.is_finite() && (now_unix() as f64) > ended {
            return Standing::Expired(format!(
                "this node's certificate expired at unix time {}",
                ended as i64
            ));
        }
        let mut last = Standing::Unreachable("no control address was given".into());
        for target in targets {
            match self.standing_at(target).await {
                Standing::Unreachable(why) => last = Standing::Unreachable(why),
                answered => return answered,
            }
        }
        last
    }

    async fn standing_at(&self, target: &str) -> Standing {
        let channel = match self.connect(target).await {
            Ok(channel) => channel,
            Err(error) => return Standing::of_failure(format!("{error:#}")),
        };
        let (outbox, rx) = mpsc::channel::<AgentMessage>(2);
        let hello = AgentMessage {
            body: Some(AgentBody::Hello(Hello {
                node_id: self.node_id.clone(),
                agent_version: crate::facts::AGENT_VERSION.to_string(),
                facts: Some(self.executor.collect_facts().await),
                known_epoch: self.executor.epoch(),
                // Read-only: never attaches, so a connected node stays so.
                probe: true,
            })),
        };
        if outbox.send(hello).await.is_err() {
            return Standing::Unreachable("could not queue the Hello".into());
        }
        let mut client = NodeSessionClient::new(channel);
        let mut inbound = match client.session(ReceiverStream::new(rx)).await {
            Ok(response) => response.into_inner(),
            Err(status) => return Standing::of_status(&status),
        };
        match tokio::time::timeout(Duration::from_secs(15), inbound.message()).await {
            Ok(Ok(Some(_))) => Standing::Accepted,
            Ok(Ok(None)) => Standing::Unreachable("the control plane closed the stream".into()),
            Ok(Err(status)) => Standing::of_status(&status),
            Err(_) => Standing::Unreachable("the control plane did not answer".into()),
        }
    }

    /// Dial, hold, redial. Returns only when `stop` is signalled.
    pub async fn run_forever(&self, mut stop: tokio::sync::watch::Receiver<bool>) {
        let max = reconnect_max();
        let min = std::cmp::min(RECONNECT_MIN, max);
        let mut delay = min;
        loop {
            if *stop.borrow() {
                return;
            }
            let target = lock(&self.endpoints).attempt();
            match self.run_once(&target, &mut stop).await {
                Ok(()) => {
                    tracing::info!("session ended cleanly");
                    delay = min;
                    // One that was welcomed restarts from the last good
                    // address; one that never was moves on to the next.
                    lock(&self.endpoints).failed();
                }
                Err(error) => {
                    tracing::warn!(target = %target, "session ended: {error:#}");
                    if let Some(refused) = error.downcast_ref::<NotLeaderRefused>() {
                        // A standby: go where it points, promptly, and keep
                        // the backoff where it was. A hint that is old, or
                        // names nothing new to dial, is a failed dial: the
                        // cursor moves on and the backoff applies.
                        let held = self.executor.epoch();
                        let mut book = lock(&self.endpoints);
                        if book.not_leader(&refused.hint, &target, held) {
                            // Followed promptly, but two replicas naming each
                            // other must not become a dial storm.
                            if book.hint_is_prompt() {
                                delay = min;
                            }
                        } else {
                            tracing::warn!(
                                hint_term = refused.hint.term,
                                held_term = held,
                                "no leader to dial from {target}"
                            );
                        }
                    } else {
                        lock(&self.endpoints).failed();
                    }
                    if error.downcast_ref::<EpochRefused>().is_some()
                        || error.downcast_ref::<ClusterRefused>().is_some()
                    {
                        // Not a flapping network: a superseded or restored
                        // control plane. Hold the slowest backoff.
                        delay = max;
                    }
                }
            }
            if *stop.borrow() {
                return;
            }
            let jittered = {
                let factor: f64 = rand::rng().random_range(0.5..1.5);
                delay.mul_f64(factor)
            };
            tracing::debug!(?jittered, "reconnecting");
            tokio::select! {
                _ = tokio::time::sleep(jittered) => {}
                _ = stop.changed() => return,
            }
            delay = std::cmp::min(delay * 2, max);
        }
    }

    /// The mTLS channel, built from the identity on disk.
    ///
    /// Rebuilt on every dial rather than held, which is what makes a renewed
    /// certificate take effect: renewal writes the new one to disk and the
    /// next dial picks it up. The window is weeks wide, so that is never
    /// urgent.
    async fn connect(&self, target: &str) -> Result<Channel> {
        let (bundle, certificate, key) = {
            let identity = lock(&self.identity);
            (
                identity.trust_bundle_pem.clone(),
                identity.certificate_pem.clone(),
                identity.key_pem.clone(),
            )
        };
        let tls = ClientTlsConfig::new()
            .ca_certificate(Certificate::from_pem(&bundle))
            .identity(TlsIdentity::from_pem(&certificate, &key));
        Channel::from_shared(format!("https://{target}"))
            .with_context(|| format!("{target} is not a usable target"))?
            .tls_config(tls)
            .context("configuring mTLS for the session")?
            .connect_timeout(Duration::from_secs(10))
            // An agent holding an idle stream is the *normal* state, so pings
            // have to be permitted without calls or the keepalive never fires
            // and a half-open connection — a NAT that forgot us, a link that
            // went away without a FIN — leaves this agent believing it is
            // connected while the control plane has already given up on it.
            // Nothing then redials, and the node is offline until the process
            // is restarted.
            .http2_keep_alive_interval(KEEPALIVE_INTERVAL)
            .keep_alive_timeout(KEEPALIVE_TIMEOUT)
            .keep_alive_while_idle(true)
            .connect()
            .await
            .inspect(|_| crate::executor::selfupdate::dialed())
            .inspect_err(|_| {
                // The dial itself failed: the control plane (or the route to
                // it) is the problem, not this version. A start that never
                // dialled successfully does not count against an update on
                // trial; one that did always does.
                crate::executor::selfupdate::forgive_failed_dial();
            })
            .with_context(|| format!("dialling {target}"))
    }

    /// Hold exactly one session, and return when it ends.
    async fn run_once(
        &self,
        target: &str,
        stop: &mut tokio::sync::watch::Receiver<bool>,
    ) -> Result<()> {
        let channel = self.connect(target).await?;
        let (outbox, rx) = mpsc::channel::<AgentMessage>(OUTBOX_DEPTH);

        // A `--reset-epoch` run against this agent's directory takes effect
        // here, on the next attempt.
        self.executor.reload_epoch().await;

        // Hello goes in before the stream is opened, so it is unavoidably the
        // first message on it — which is what the control plane requires, and
        // what lets it bind this connection to an identity before anything
        // else is said.
        outbox
            .send(AgentMessage {
                body: Some(AgentBody::Hello(Hello {
                    node_id: self.node_id.clone(),
                    agent_version: crate::facts::AGENT_VERSION.to_string(),
                    facts: Some(self.executor.collect_facts().await),
                    known_epoch: self.executor.epoch(),
                    probe: false,
                })),
            })
            .await
            .context("queueing the Hello")?;

        let mut client = NodeSessionClient::new(channel.clone())
            .max_decoding_message_size(MAX_MESSAGE_BYTES)
            .max_encoding_message_size(MAX_MESSAGE_BYTES);
        let mut inbound = client
            .session(ReceiverStream::new(rx))
            .await
            .map_err(|status| refusal(&status))?
            .into_inner();

        let beat = tasks::vital(
            "heartbeat",
            heartbeat_loop(
                outbox.clone(),
                Arc::clone(&self.executor),
                self.heartbeat_interval,
            ),
        );
        let renew = tasks::vital(
            "certificate renewal",
            renewal_loop(channel, self.renewal_state()),
        );

        let result = self.read_loop(target, &mut inbound, &outbox, stop).await;

        // Everything in flight is abandoned deliberately. A command whose
        // result cannot be delivered must not be reported as anything.
        beat.abort();
        renew.abort();
        self.executor.stop_outbound();
        for (_, flag) in lock(&self.running).drain() {
            flag.store(true, Ordering::SeqCst);
        }
        result
    }

    /// Take a `Welcome`: hold its cluster id against this identity's, then its
    /// epoch against the stored mark. A cluster mismatch or a stale epoch ends
    /// the session before anything is acted on, and is logged. A cluster id is
    /// recorded only once the epoch was accepted, so a `Welcome` that is
    /// refused for being stale never confirms anything.
    async fn take_welcome(&self, cluster_id: &str, epoch: u64) -> Result<()> {
        let decision = {
            let identity = lock(&self.identity);
            let ca_cluster =
                crate::identity::cluster_id_of(&identity.trust_bundle_pem).unwrap_or_default();
            let decision = crate::identity::decide_cluster(&identity.meta, cluster_id, &ca_cluster);
            if decision == crate::identity::ClusterDecision::Refuse {
                let reason = format!(
                    "the control plane belongs to cluster {cluster_id}, but this node \
                     was enrolled in cluster {}; refusing it (re-enrol the node to move it)",
                    identity.meta.cluster_id
                );
                tracing::error!(node = %self.node_id, "{reason}");
                return Err(ClusterRefused(reason).into());
            }
            decision
        };
        let mut accepted = false;
        match self.executor.accept_welcome(epoch).await {
            Ok(()) => accepted = true,
            Err(reason) if reason.starts_with(crate::executor::STALE_EPOCH) => {
                let stored = self.executor.epoch();
                tracing::warn!(
                    node = %self.node_id,
                    welcome_epoch = epoch,
                    stored_epoch = stored,
                    "refusing the control plane: welcome epoch {epoch} older than stored {stored}"
                );
                return Err(EpochRefused(reason).into());
            }
            Err(reason) => {
                // This node cannot write down what it was told. The
                // session is kept, so the node stays visible and its
                // heartbeats flow; a command carrying the new epoch is
                // refused with `EpochPersistError`, and each one tries
                // the write again, so it recovers when the disk does.
                tracing::error!(
                    directory = ?self.executor.epoch_dir(),
                    "{reason}; keeping the session, commands carrying the \
                     new epoch are refused until it can be written"
                );
            }
        }
        if let (true, crate::identity::ClusterDecision::Adopt(id)) = (accepted, decision) {
            // The update is under the lock; the write runs on a blocking
            // thread, not an async worker.
            {
                let mut identity = lock(&self.identity);
                identity.meta.cluster_id = id;
                identity.meta.cluster_confirmed = true;
            }
            let shared = Arc::clone(&self.identity);
            // Whatever the identity is *now* is what gets written, under the
            // lock every save takes, so a renewal in between is not undone.
            match tokio::task::spawn_blocking(move || lock(&shared).save()).await {
                Ok(Ok(())) => {}
                // Not fatal: the next Welcome confirms it again.
                Ok(Err(error)) => tracing::warn!("recording the cluster id: {error:#}"),
                Err(error) => tracing::warn!("recording the cluster id did not finish: {error}"),
            }
        }
        // What the containers made from now on say they belong to.
        {
            let identity = lock(&self.identity);
            if identity.meta.cluster_confirmed {
                crate::executor::labels::set_install(&identity.meta.cluster_id);
            }
        }
        Ok(())
    }

    async fn read_loop(
        &self,
        target: &str,
        inbound: &mut tonic::Streaming<crate::proto::ControlMessage>,
        outbox: &mpsc::Sender<AgentMessage>,
        stop: &mut tokio::sync::watch::Receiver<bool>,
    ) -> Result<()> {
        // Dropped with the session, whichever way it ends.
        let mut _outbound_task = AbortOnDrop(None);
        loop {
            let message = tokio::select! {
                message = inbound.message() => message,
                _ = stop.changed() => return Ok(()),
            };
            let message = match message {
                Ok(message) => message,
                Err(status) if is_epoch_refusal(&status) => return Err(refusal(&status)),
                Err(status) => {
                    return Err(anyhow::Error::new(status))
                        .context("reading from the control plane")
                }
            };
            let Some(message) = message else {
                return Ok(()); // Clean end of stream.
            };
            match message.body {
                Some(ControlBody::Welcome(welcome)) => {
                    self.take_welcome(&welcome.cluster_id, welcome.epoch)
                        .await?;
                    self.take_endpoints(target, &welcome.endpoints).await;
                    tracing::info!(
                        cluster = %welcome.cluster_id,
                        epoch = welcome.epoch,
                        node = %self.node_id,
                        "session established"
                    );
                    // The first Welcome of a freshly installed version is what
                    // confirms it; until then it can be rolled back.
                    crate::executor::selfupdate::confirm();
                    _outbound_task = AbortOnDrop(self.start_outbound(&welcome));
                }
                Some(ControlBody::Command(command)) => {
                    self.start_command(command, outbox.clone());
                }
                Some(ControlBody::Cancel(cancel)) => {
                    apply_cancel(&self.executor, &self.running, &cancel);
                }
                Some(ControlBody::NotLeader(hint)) => {
                    return Err(NotLeaderRefused {
                        hint: Hint {
                            leader: hint.leader,
                            endpoints: hint.endpoints,
                            term: hint.term,
                        },
                    }
                    .into());
                }
                None => {}
            }
        }
    }

    /// A `Welcome` came over mTLS from `target`: it is the leader, so it is
    /// the last good endpoint, and it and the endpoints it lists join the
    /// list. Only the learned part is persisted (the operator's targets come
    /// from `--control` at each start), and only when it differs from what the
    /// identity holds.
    async fn take_endpoints(&self, target: &str, advertised: &[String]) {
        let list = {
            let mut book = lock(&self.endpoints);
            book.welcomed(target, advertised);
            book.learned().to_vec()
        };
        {
            let mut identity = lock(&self.identity);
            if identity.meta.control_endpoints == list {
                return;
            }
            identity.meta.control_endpoints = list;
        }
        let shared = Arc::clone(&self.identity);
        match tokio::task::spawn_blocking(move || lock(&shared).save()).await {
            Ok(Ok(())) => {}
            // Not fatal: the next Welcome writes it again.
            Ok(Err(error)) => tracing::warn!("recording the control endpoints: {error:#}"),
            Err(error) => tracing::warn!("recording the control endpoints did not finish: {error}"),
        }
    }

    /// Begin, or stop, the outbound-reachability check the `Welcome` asks for
    /// (#295). With `probe_outbound` unset the agent makes no request at all.
    ///
    /// The returned task is the session's: `read_loop` aborts it when the
    /// session ends, so a check that was still running cannot outlive it.
    fn start_outbound(
        &self,
        welcome: &crate::proto::Welcome,
    ) -> Option<tokio::task::JoinHandle<()>> {
        if !welcome.probe_outbound {
            self.executor.stop_outbound();
            return None;
        }
        let executor = Arc::clone(&self.executor);
        let endpoints = welcome.hf_endpoints.clone();
        let registries = welcome.probe_registries.clone();
        Some(tokio::spawn(async move {
            executor.probe_outbound(endpoints, registries, true).await;
        }))
    }

    /// Start a command on its own task.
    ///
    /// Concurrently with the heartbeat, which is the point: a pull takes
    /// minutes, and an agent that ran it inline would stop reporting in and be
    /// declared unreachable *while it was busy doing exactly what it was
    /// asked*. In Python this needed a worker thread because DockerService is
    /// synchronous; here the Docker client is async, so it is simply a task.
    fn start_command(&self, command: Command, outbox: mpsc::Sender<AgentMessage>) {
        let id = command.command_id.clone();
        let flag: CancelFlag = Arc::new(AtomicBool::new(false));
        lock(&self.running).insert(id.clone(), Arc::clone(&flag));
        let executor = Arc::clone(&self.executor);
        let running = Arc::clone(&self.running);
        let context = CommandContext {
            cancel: Arc::clone(&flag),
            progress: Some(ProgressSink::new(id.clone(), outbox.clone())),
        };
        tokio::spawn(async move {
            let result = answered(&id, executor.execute(command, context)).await;
            let result = fit_result(&id, result);
            lock(&running).remove(&id);
            // A closed outbox means the stream went away while we worked. The
            // result is dropped rather than logged as an error: the caller has
            // already been told "unknown", which is the truth.
            if outbox
                .send(AgentMessage {
                    body: Some(AgentBody::Result(result)),
                })
                .await
                .is_err()
            {
                tracing::debug!(command = %id, "the session ended before the result could be sent");
            }
        });
    }
}

/// Room kept for the message around a result (its envelope and framing).
const RESULT_HEADROOM: usize = 4096;

/// A result that fits in one message, or a typed failure that says it did not.
///
/// A message over [`MAX_MESSAGE_BYTES`] is refused by the control plane's
/// server as a protocol error, which ends the stream and abandons every other
/// command running on it: one oversized answer would take a deploy down with
/// it. The command is answered instead, with the size, so the caller can ask
/// for less.
fn fit_result(id: &str, result: crate::proto::CommandResult) -> crate::proto::CommandResult {
    use prost::Message;
    let size = result.encoded_len();
    if size + RESULT_HEADROOM <= MAX_MESSAGE_BYTES {
        return result;
    }
    tracing::warn!(command = %id, size, "a result is over the message limit; answering with a failure");
    crate::executor::failure(
        id.to_string(),
        RESULT_TOO_LARGE,
        format!(
            "the result is {size} bytes, over the {MAX_MESSAGE_BYTES} byte limit of one \
             message; ask for less (a shorter tail, a narrower listing)"
        ),
    )
}

/// The `CommandFailure.type` of a result too large to send.
pub const RESULT_TOO_LARGE: &str = "ResultTooLarge";

/// A command's result, whatever happened to it. One that panicked is a failed
/// command with a reason: the control plane would otherwise wait out its whole
/// deadline for an answer that was never coming.
async fn answered(
    id: &str,
    work: impl std::future::Future<Output = crate::proto::CommandResult>,
) -> crate::proto::CommandResult {
    tasks::caught(work).await.unwrap_or_else(|panic| {
        tracing::error!(command = %id, "a command panicked: {panic}");
        crate::executor::failure(
            id.to_string(),
            "NativeRuntimeError",
            format!("the agent failed while running this command: {panic}"),
        )
    })
}

/// Aborts the task it holds when dropped.
struct AbortOnDrop(Option<tokio::task::JoinHandle<()>>);

impl Drop for AbortOnDrop {
    fn drop(&mut self) {
        if let Some(task) = self.0.take() {
            task.abort();
        }
    }
}

async fn heartbeat_loop(
    outbox: mpsc::Sender<AgentMessage>,
    executor: Arc<Executor>,
    interval: Duration,
) {
    let mut seq = 0u64;
    let mut ticker = tokio::time::interval(interval);
    // The first tick fires immediately; the Hello has already carried facts,
    // so skip it and beat on the interval.
    ticker.tick().await;
    loop {
        ticker.tick().await;
        seq += 1;
        let message = AgentMessage {
            body: Some(AgentBody::Heartbeat(Heartbeat {
                seq,
                sent_unix: now_unix(),
                facts: Some(executor.collect_facts().await),
            })),
        };
        if outbox.send(message).await.is_err() {
            return;
        }
    }
}

/// An error and everything it was caused by, ``: ``-joined.
fn error_chain(error: &(dyn std::error::Error + 'static)) -> String {
    let mut text = error.to_string();
    let mut source = error.source();
    while let Some(cause) = source {
        text.push_str(": ");
        text.push_str(&cause.to_string());
        source = cause.source();
    }
    text
}

fn now_unix() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

// ── Certificate renewal ─────────────────────────────────────────────────────

/// Renewal fractions, matching `spark_pulse.agent.identity.renewal_delay`.
///
/// Jittered across a wide band rather than a fixed point, because a rack of
/// Sparks enrolled in the same hour would otherwise all renew in the same
/// minute ninety days later.
const RENEWAL_FRACTION_MIN: f64 = 0.50;
const RENEWAL_FRACTION_MAX: f64 = 0.80;

/// After a failed renewal, before trying again. A node certificate is valid
/// for ninety days, so there is a great deal of time to retry in — and no
/// reason to hammer a control plane that is having a bad day.
const RENEWAL_RETRY: Duration = Duration::from_secs(300);

/// What the renewal task needs: where to write, and what it holds now.
type Shared = Arc<Mutex<AgentIdentity>>;

impl Agent {
    fn renewal_state(&self) -> Option<Shared> {
        // Only meaningful once we know when the certificate expires. An
        // identity with no window recorded is one written before expiry was
        // tracked; renewing on a guess would be worse than leaving it.
        let identity = lock(&self.identity);
        (identity.meta.not_after > 0.0).then(|| Arc::clone(&self.identity))
    }
}

/// Renew the node's certificate before it expires, over the channel the
/// *current* certificate already authenticated.
///
/// That is what makes renewal need no token and no operator. Without it a node
/// simply stops being able to connect ninety days after it was installed —
/// silently, and long after anyone would connect the two events.
///
/// The new certificate is written to disk and takes effect on the next dial.
/// The window is weeks wide, so that is never urgent, and reconnecting on
/// purpose to pick it up would be a self-inflicted outage.
async fn renewal_loop(channel: Channel, state: Option<Shared>) {
    let Some(state) = state else { return };
    loop {
        let delay = {
            let identity = lock(&state);
            renewal_delay(identity.meta.not_before, identity.meta.not_after)
        };
        tokio::time::sleep(delay).await;
        match renew_once(&channel, &state).await {
            Ok(node_id) => tracing::info!(node = %node_id, "renewed certificate"),
            Err(error) => {
                tracing::warn!("certificate renewal failed: {error:#}");
                tokio::time::sleep(RENEWAL_RETRY).await;
            }
        }
    }
}

async fn renew_once(channel: &Channel, state: &Shared) -> Result<String> {
    use crate::proto::enrollment_client::EnrollmentClient;
    use crate::proto::RenewRequest;

    let pair = crate::identity::build_csr(crate::identity::CSR_COMMON_NAME)?;
    let issued = EnrollmentClient::new(channel.clone())
        .max_decoding_message_size(MAX_MESSAGE_BYTES)
        .max_encoding_message_size(MAX_MESSAGE_BYTES)
        .renew(RenewRequest {
            csr_pem: pair.csr_pem.clone().into_bytes(),
            facts: None,
        })
        .await
        .map_err(|status| anyhow::anyhow!("the control plane refused: {}", status.message()))?
        .into_inner();

    apply_renewed(state, pair.key_pem.into_bytes(), issued)
}

/// Fold an issued certificate into the *current* identity and save the whole
/// of it, under the one lock every save takes.
fn apply_renewed(
    state: &Shared,
    key_pem: Vec<u8>,
    issued: crate::proto::Identity,
) -> Result<String> {
    let mut identity = lock(state);
    // The pin is *checked*, not replaced. A renewal that arrives carrying a
    // different trust bundle is the one thing a pin exists to catch, and
    // adopting it would delete the protection at exactly the moment it
    // mattered.
    if !identity.verify_pin(&issued.trust_bundle_pem) {
        anyhow::bail!(
            "the trust bundle offered on renewal does not match the pin recorded \
             at enrolment; refusing it"
        );
    }
    identity.key_pem = key_pem;
    identity.certificate_pem = issued.certificate_pem;
    identity.trust_bundle_pem = issued.trust_bundle_pem;
    identity.meta.not_before = issued.not_before_unix as f64;
    identity.meta.not_after = issued.not_after_unix as f64;
    identity.meta.epoch = issued.epoch;
    identity.save().context("writing the renewed identity")?;
    Ok(identity.meta.node_id.clone())
}

/// How long to wait before renewing: jittered over 50–80% of the lifetime.
///
/// Never negative — a certificate already past its renewal point renews now.
fn renewal_delay(not_before: f64, not_after: f64) -> Duration {
    let lifetime = (not_after - not_before).max(0.0);
    let fraction = rand::rng().random_range(RENEWAL_FRACTION_MIN..RENEWAL_FRACTION_MAX);
    let renew_at = not_before + lifetime * fraction;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    Duration::from_secs_f64((renew_at - now).max(0.0))
}

/// Cancel a command that is running here, unless the cancel comes from a
/// superseded control plane (its epoch is fenced like a command's).
///
/// Only for a command actually running here. A cancel for one that already
/// finished is dropped rather than remembered, so nothing accumulates for the
/// life of the process.
fn apply_cancel(
    executor: &Executor,
    running: &Mutex<HashMap<String, CancelFlag>>,
    cancel: &crate::proto::Cancel,
) {
    // Epoch 0 is unfenced: a cancel only stops work, so a control plane that
    // was rolled back may still stop its own commands.
    if cancel.epoch != 0 && executor.is_stale(cancel.epoch) {
        tracing::warn!(
            command = %cancel.command_id,
            epoch = cancel.epoch,
            "ignoring a cancel from a superseded control plane"
        );
        return;
    }
    if let Some(flag) = lock(running).get(&cancel.command_id) {
        tracing::debug!(command = %cancel.command_id, "cancelled");
        flag.store(true, Ordering::SeqCst);
    }
}

#[cfg(test)]
mod tests {
    use super::Standing;

    #[test]
    fn a_result_over_the_message_limit_is_a_typed_failure_not_a_session_reset() {
        use crate::proto::command_result::Outcome;
        let huge = crate::proto::CommandResult {
            command_id: "c9".into(),
            outcome: Some(Outcome::Text(crate::proto::StringValue {
                value: "x".repeat(super::MAX_MESSAGE_BYTES),
            })),
        };
        let fitted = super::fit_result("c9", huge);
        assert_eq!(fitted.command_id, "c9");
        let Some(Outcome::Failure(failure)) = fitted.outcome else {
            panic!("an oversized result must become a failure");
        };
        assert_eq!(failure.r#type, super::RESULT_TOO_LARGE);
        assert!(
            failure.message.contains("ask for less"),
            "{}",
            failure.message
        );
        // One that fits passes through untouched.
        let small = crate::proto::CommandResult {
            command_id: "c1".into(),
            outcome: Some(Outcome::Text(crate::proto::StringValue {
                value: "ok".into(),
            })),
        };
        assert_eq!(super::fit_result("c1", small.clone()), small);
    }

    #[tokio::test]
    async fn a_command_that_panics_is_a_failed_command_with_the_reason() {
        let result = super::answered("c1", async { panic!("no such rank") }).await;
        assert_eq!(result.command_id, "c1");
        let Some(crate::proto::command_result::Outcome::Failure(failure)) = result.outcome else {
            panic!("a panicking command must answer as failed");
        };
        assert!(
            failure.message.contains("no such rank"),
            "{}",
            failure.message
        );
    }

    #[test]
    fn a_refused_certificate_is_its_own_standing_and_a_network_failure_is_not() {
        for text in [
            "received fatal alert: CertificateExpired",
            "tls: certificate expired",
        ] {
            assert_eq!(
                Standing::of_failure(text.into()).word(),
                "expired",
                "{text}"
            );
        }
        for text in [
            "invalid peer certificate: Expired",
            "invalid peer certificate: NotValidForName",
            "invalid peer certificate: UnknownIssuer",
            "received fatal alert: UnknownCA",
            "dialling 10.0.0.1:8110: connection refused",
            "dialling 10.0.0.1:8110: deadline has elapsed",
        ] {
            assert_eq!(
                Standing::of_failure(text.into()).word(),
                "unreachable",
                "{text}"
            );
        }
    }

    fn refusal(code: Option<&str>) -> tonic::Status {
        let mut status = tonic::Status::permission_denied("refused");
        if let Some(code) = code {
            status
                .metadata_mut()
                .insert("x-spark-pulse-standing", code.parse().unwrap());
        }
        status
    }

    #[test]
    fn only_the_ledgers_own_code_makes_a_refusal_a_standing() {
        for (code, word) in [
            (Some("awaiting"), "awaiting"),
            (Some("not-enrolled"), "unknown"),
            (Some("denied"), "denied"),
            // A refusal that is no verdict (a claimed id that is not the
            // certificate's, an older control plane) is never "denied".
            (None, "unreachable"),
            (Some("something-new"), "unreachable"),
        ] {
            assert_eq!(Standing::of_status(&refusal(code)).word(), word, "{code:?}");
        }
    }

    #[test]
    fn an_alert_in_the_sources_of_a_status_is_read_not_only_its_message() {
        let alert = std::io::Error::other("received fatal alert: CertificateExpired");
        let status = tonic::Status::from_error(Box::new(alert));
        assert_eq!(Standing::of_status(&status).word(), "expired");
        let other =
            tonic::Status::from_error(Box::new(std::io::Error::other("connection refused")));
        assert_eq!(Standing::of_status(&other).word(), "unreachable");
    }

    use super::*;

    #[tokio::test]
    async fn a_stale_cancel_is_ignored_and_a_current_one_applies() {
        let executor = Executor::connect().await;
        executor.note_epoch(5).await.unwrap();
        let flag: CancelFlag = Arc::new(AtomicBool::new(false));
        let running = Mutex::new(HashMap::from([("c".to_string(), Arc::clone(&flag))]));
        let cancel = |epoch| crate::proto::Cancel {
            command_id: "c".into(),
            epoch,
        };

        apply_cancel(&executor, &running, &cancel(4));
        assert!(!flag.load(Ordering::SeqCst));

        apply_cancel(&executor, &running, &cancel(5));
        assert!(flag.load(Ordering::SeqCst));

        flag.store(false, Ordering::SeqCst);
        apply_cancel(&executor, &running, &cancel(0));
        assert!(flag.load(Ordering::SeqCst), "epoch 0 is not fenced");
    }

    #[test]
    fn renewal_lands_inside_the_certificates_life() {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs_f64();
        let lifetime = 90.0 * 86_400.0;
        for _ in 0..200 {
            let delay = renewal_delay(now, now + lifetime).as_secs_f64();
            assert!(delay >= lifetime * RENEWAL_FRACTION_MIN - 1.0, "{delay}");
            assert!(delay <= lifetime * RENEWAL_FRACTION_MAX + 1.0, "{delay}");
        }
    }

    #[test]
    fn an_overdue_certificate_renews_now_rather_than_never() {
        let long_ago = 1_000_000.0;
        assert_eq!(renewal_delay(long_ago, long_ago + 10.0), Duration::ZERO);
    }

    #[test]
    fn a_confirmed_cluster_is_held_and_an_unconfirmed_one_is_learned_once() {
        use crate::identity::{decide_cluster, ClusterDecision, IdentityMeta};
        let meta = |id: &str, confirmed| IdentityMeta {
            cluster_id: id.into(),
            cluster_confirmed: confirmed,
            ..Default::default()
        };
        let decide = |m: IdentityMeta, welcome: &str, ca: &str| decide_cluster(&m, welcome, ca);
        assert_eq!(decide(meta("x", true), "x", "x"), ClusterDecision::Accept);
        assert_eq!(decide(meta("x", true), "y", "x"), ClusterDecision::Refuse);
        assert_eq!(decide(meta("x", true), "", "x"), ClusterDecision::Accept);
        // The CA's own id is adopted and confirmed, once.
        assert_eq!(
            decide(meta("old", false), "ca", "ca"),
            ClusterDecision::Adopt("ca".into())
        );
        // What an older control plane invented per start is never pinned.
        assert_eq!(
            decide(meta("x", false), "uuid4", "ca"),
            ClusterDecision::Accept
        );
    }

    #[tokio::test]
    async fn a_stale_welcome_never_confirms_a_cluster_id() {
        let dir = std::env::temp_dir().join(format!("sp-cluster-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let identity = AgentIdentity {
            directory: dir.clone(),
            meta: crate::identity::IdentityMeta {
                node_id: "n".into(),
                cluster_id: "old".into(),
                ..Default::default()
            },
            key_pem: vec![],
            certificate_pem: vec![],
            trust_bundle_pem: CA_PEM.as_bytes().to_vec(),
        };
        let executor = Arc::new(Executor::connect().await);
        executor.note_epoch(9).await.unwrap();
        let agent = Agent::new(identity, "127.0.0.1:1".into(), executor);

        assert!(agent.take_welcome(ca_id(), 3).await.is_err());
        {
            let held = lock(&agent.identity);
            assert_eq!(held.meta.cluster_id, "old");
            assert!(!held.meta.cluster_confirmed);
        }
        // An id that is not the CA's digest (an older control plane's uuid4)
        // is accepted for the session and never pinned.
        agent.take_welcome("not-the-ca-digest", 10).await.unwrap();
        {
            let held = lock(&agent.identity);
            assert_eq!(held.meta.cluster_id, "old");
            assert!(!held.meta.cluster_confirmed);
        }
        agent.take_welcome(ca_id(), 11).await.unwrap();
        let held = lock(&agent.identity);
        assert_eq!(held.meta.cluster_id, ca_id());
        assert!(held.meta.cluster_confirmed);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn an_added_certificate_does_not_change_the_cluster_id() {
        const BUNDLE: &str = include_str!("../../tests/fixtures/cluster_ca_bundle.pem");
        assert_eq!(
            crate::identity::cluster_id_of(BUNDLE.as_bytes()).unwrap(),
            ca_id()
        );
    }

    #[test]
    fn rust_and_python_derive_the_same_cluster_id_from_the_same_ca() {
        assert_eq!(
            crate::identity::cluster_id_of(CA_PEM.as_bytes()).unwrap(),
            ca_id()
        );
    }

    const CA_PEM: &str = include_str!("../../tests/fixtures/cluster_ca.pem");
    const CA_ID: &str = include_str!("../../tests/fixtures/cluster_ca.id");

    fn ca_id() -> &'static str {
        CA_ID.trim()
    }

    fn test_identity(dir: &std::path::Path) -> AgentIdentity {
        AgentIdentity {
            directory: dir.to_path_buf(),
            meta: crate::identity::IdentityMeta {
                node_id: "n".into(),
                cluster_id: "old".into(),
                not_before: 1.0,
                not_after: 2.0,
                ..Default::default()
            },
            key_pem: b"key-1".to_vec(),
            certificate_pem: b"cert-1".to_vec(),
            trust_bundle_pem: CA_PEM.as_bytes().to_vec(),
        }
    }

    fn issued(cert: &str) -> crate::proto::Identity {
        crate::proto::Identity {
            certificate_pem: cert.as_bytes().to_vec(),
            trust_bundle_pem: CA_PEM.as_bytes().to_vec(),
            not_before_unix: 10,
            not_after_unix: 20,
            epoch: 4,
            ..Default::default()
        }
    }

    #[tokio::test]
    async fn renewal_after_adoption_keeps_the_cluster_and_a_welcome_save_keeps_the_renewal() {
        let dir = std::env::temp_dir().join(format!("sp-share-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let executor = Arc::new(Executor::connect().await);
        let agent = Agent::new(test_identity(&dir), "127.0.0.1:1".into(), executor);
        let shared = agent.renewal_state().expect("a window is recorded");

        // Adoption, then a renewal: the renewal keeps the id and confirmation.
        agent.take_welcome(ca_id(), 1).await.unwrap();
        apply_renewed(&shared, b"key-2".to_vec(), issued("cert-2")).unwrap();
        {
            let held = lock(&agent.identity);
            assert_eq!(held.meta.cluster_id, ca_id());
            assert!(held.meta.cluster_confirmed);
            assert_eq!(held.certificate_pem, b"cert-2");
        }

        // A later Welcome save keeps the renewed certificate and key.
        agent.take_welcome(ca_id(), 2).await.unwrap();
        let on_disk = AgentIdentity::load(&dir).unwrap().unwrap();
        assert_eq!(on_disk.certificate_pem, b"cert-2");
        assert_eq!(on_disk.key_pem, b"key-2");
        assert_eq!(on_disk.meta.cluster_id, ca_id());
        assert!(on_disk.meta.cluster_confirmed);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn a_confirmed_identity_refuses_another_clusters_welcome() {
        let dir = std::env::temp_dir().join(format!("sp-refuse-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut identity = test_identity(&dir);
        identity.meta.cluster_confirmed = true;
        let executor = Arc::new(Executor::connect().await);
        let agent = Agent::new(identity, "127.0.0.1:1".into(), executor);
        let error = agent.take_welcome("other", 5).await.unwrap_err();
        assert!(error.downcast_ref::<ClusterRefused>().is_some());
        assert_eq!(lock(&agent.identity).meta.cluster_id, "old");
        assert_eq!(
            agent.executor.epoch(),
            0,
            "a refused cluster raises no mark"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }
    #[tokio::test]
    async fn the_list_is_written_only_after_a_welcome_and_survives_a_restart() {
        let dir = std::env::temp_dir().join(format!("sp-endpoints-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let executor = Arc::new(Executor::connect().await);
        let agent = Agent::new(test_identity(&dir), "a:1,b:1".into(), executor);

        // Nothing is persisted by dialling, nor by a hint.
        let hint = Hint {
            leader: "leader:1".into(),
            ..Default::default()
        };
        assert!(lock(&agent.endpoints).not_leader(&hint, "a:1", 0));
        assert_eq!(
            lock(&agent.identity).meta.control_endpoints,
            Vec::<String>::new()
        );

        // A Welcome from the hinted address learns it, with what it
        // advertised; the operator's own a and b are not written.
        agent.take_endpoints("leader:1", &["c:1".to_string()]).await;
        let on_disk = AgentIdentity::load(&dir).unwrap().unwrap();
        assert_eq!(on_disk.meta.control_endpoints, vec!["leader:1", "c:1"]);

        // A restart naming one target: it first, then what was learned.
        let executor = Arc::new(Executor::connect().await);
        let again = Agent::new(on_disk.clone(), "a:1".into(), executor);
        assert_eq!(
            lock(&again.endpoints).order(),
            vec!["a:1", "leader:1", "c:1"]
        );

        // --control moved to z: it is dialled first and a is gone.
        let executor = Arc::new(Executor::connect().await);
        let moved = Agent::new(on_disk, "z:1".into(), executor);
        assert_eq!(lock(&moved.endpoints).attempt(), "z:1");
        assert!(!lock(&moved.endpoints).order().contains(&"a:1".to_string()));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn a_single_endpoint_install_dials_that_endpoint() {
        let dir = std::env::temp_dir().join(format!("sp-single-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let executor = Arc::new(Executor::connect().await);
        let agent = Agent::new(test_identity(&dir), "only:8110".into(), executor);
        assert_eq!(lock(&agent.endpoints).attempt(), "only:8110");
        let _ = std::fs::remove_dir_all(&dir);
    }
}
