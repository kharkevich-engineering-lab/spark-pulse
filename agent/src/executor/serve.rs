//! Serving one snapshot to one peer (#294).
//!
//! **This is a new inbound surface on every node.** Until now an agent only
//! dialled out; the one other port it ever opens is the image pull's loopback
//! relay. `ServeSnapshot` opens one more, for one transfer, and the whole
//! design is to make it as small as that sentence says:
//!
//! * **One port, listed addresses only.** An ephemeral port, bound on exactly
//!   the addresses the control plane names (the fabric's first). An empty list
//!   or any unspecified address (`0.0.0.0`, `::`) is refused: nothing here ever
//!   listens on every interface. The port is closed by `StopServe`, by the
//!   ticket's expiry, or shortly after the ticket's file set has been read
//!   once. An agent with no live serve listens on nothing new.
//! * **mTLS, and who.** The listener demands a client certificate chaining to
//!   the cluster CA, and the certificate's SPIFFE id must be the *destination
//!   named in the ticket*. A certificate from another CA never completes the
//!   handshake; the right CA with the wrong node is answered `403` naming why.
//! * **A ticket, and which.** mTLS says who; the ticket says *which snapshot
//!   and which files*, so a compromised peer cannot read another node's whole
//!   cache. The control plane mints a random key per serve and hands it to this
//!   agent as `ticket_verifier`, so no agent holds a long-lived secret. The
//!   ticket is an HMAC over destination, source, repository, revision, the
//!   file list's hash, expiry and a nonce; it names both nodes, lasts at most
//!   fifteen minutes, and is spent once its file set has been read.
//! * **Confined.** A request names one path from the ticket's own file list;
//!   it is resolved inside the repository directory, and a symlink may leave it
//!   only into the hub's `blobs/` (where a snapshot's links point), never
//!   anywhere else.
//!
//! The transport is HTTP/1 with `Range`: `GET /v1/read/<path>` with the ticket
//! in `X-Snapshot-Ticket`. Several connections saturate a link more simply than
//! gRPC's flow-control windows, and the handler is generic over an allowed root
//! and a ticket scope so OCI blobs (#288) could use it later.

use std::collections::{HashMap, HashSet};
use std::net::{IpAddr, SocketAddr};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use http_body_util::{combinators::BoxBody, BodyExt, Full, StreamBody};
use hyper::body::{Bytes, Frame, Incoming};
use hyper::service::service_fn;
use hyper_util::rt::TokioIo;
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use tokio::io::{AsyncReadExt, AsyncSeekExt};
use tokio::sync::Notify;
use tokio::task::JoinSet;

use crate::proto::{ServeSnapshot, SnapshotServed};

use super::{cache, OpError};

/// The longest a serve may live.
pub const MAX_TTL_SECONDS: u32 = 900;

/// One chunk of a response body.
const CHUNK: usize = 1 << 20;

/// How long a finished serve lets a response still in flight drain, after the
/// port is already closed to new connections.
pub const DRAIN: Duration = Duration::from_secs(3);

const TRUST_DOMAIN_PREFIX: &str = "spiffe://spark-pulse/node/";

// ── The ticket ───────────────────────────────────────────────────────────────

/// The control plane mints tickets and the source verifies them; this is the
/// source's half, and `spark_pulse/tools/snapshot_ticket.py` the other. The two
/// agree on one canonical string, which is why it is written out here.
pub mod ticket {
    use base64::engine::general_purpose::URL_SAFE_NO_PAD;
    use base64::Engine as _;
    use hmac::{Hmac, Mac};
    use serde::{Deserialize, Serialize};
    use sha2::{Digest, Sha256};

    type HmacSha256 = Hmac<Sha256>;

    /// What a ticket says, as carried in it. Authenticated by the MAC, not by
    /// being secret.
    #[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
    pub struct Claims {
        /// The node allowed to read: its certificate's SPIFFE id names it.
        pub dest: String,
        /// The node serving; the agent refuses a ticket for another.
        pub src: String,
        /// The repository as the control plane named it (`~/...` form).
        pub repo_path: String,
        pub revision: String,
        /// The files the ticket opens, repo-relative.
        pub files: Vec<String>,
        /// Hex SHA-256 of the sorted file list, joined with newlines.
        pub files_sha256: String,
        pub expires: i64,
        pub nonce: String,
    }

    /// Why a ticket was refused. Each is a named reason, not a status code.
    #[derive(Debug, Clone, PartialEq, Eq)]
    pub enum Refusal {
        Malformed(String),
        BadSignature,
        TamperedFileList,
        Expired,
        WrongSource,
        WrongSnapshot,
        WrongDestination,
        Replayed,
        PathNotListed,
    }

    /// What the listener says when a ticket's time is up. The destination
    /// reads it back (`X-Refusal`) to tell the one refusal a fresh serve cures.
    pub const EXPIRED_REASON: &str = "ticket expired";

    impl Refusal {
        pub fn reason(&self) -> String {
            match self {
                Self::Malformed(why) => format!("malformed ticket: {why}"),
                Self::BadSignature => "ticket signature does not match".into(),
                Self::TamperedFileList => "ticket file list does not match its hash".into(),
                Self::Expired => EXPIRED_REASON.into(),
                Self::WrongSource => "ticket is for another source node".into(),
                Self::WrongSnapshot => "ticket is for another snapshot".into(),
                Self::WrongDestination => {
                    "client certificate is not the ticket's destination node".into()
                }
                Self::Replayed => "ticket already used: its file set has been read".into(),
                Self::PathNotListed => "path is not in the ticket's file list".into(),
            }
        }
    }

    /// Hex SHA-256 over the file list, sorted and newline-joined.
    pub fn files_hash(files: &[String]) -> String {
        let mut sorted: Vec<&str> = files.iter().map(String::as_str).collect();
        sorted.sort_unstable();
        format!("{:x}", Sha256::digest(sorted.join("\n").as_bytes()))
    }

    /// The MAC covers the claims' JSON bytes exactly as carried, so a ticket
    /// is authenticated *before* anything parses it.
    fn mac(key: &[u8], body: &[u8]) -> HmacSha256 {
        let mut mac = HmacSha256::new_from_slice(key).expect("HMAC takes any key length");
        mac.update(body);
        mac
    }

    /// `v1.<claims, base64url JSON>.<hex MAC over that JSON>`.
    pub fn encode(key: &[u8], claims: &Claims) -> String {
        let body = serde_json::to_vec(claims).expect("claims serialise");
        let tag = mac(key, &body).finalize().into_bytes();
        let hex: String = tag.iter().map(|b| format!("{b:02x}")).collect();
        format!("v1.{}.{hex}", URL_SAFE_NO_PAD.encode(body))
    }

    /// Check a ticket's shape, signature and file list, and return its claims.
    /// Expiry, source, snapshot and replay are the listener's to judge.
    pub fn open(key: &[u8], ticket: &str) -> Result<Claims, Refusal> {
        let mut parts = ticket.trim().splitn(3, '.');
        let (Some("v1"), Some(body), Some(tag)) = (parts.next(), parts.next(), parts.next()) else {
            return Err(Refusal::Malformed("expected v1.<claims>.<mac>".into()));
        };
        let body = URL_SAFE_NO_PAD
            .decode(body)
            .map_err(|_| Refusal::Malformed("claims are not base64url".into()))?;
        let tag = decode_hex(tag).ok_or_else(|| Refusal::Malformed("mac is not hex".into()))?;
        mac(key, &body)
            .verify_slice(&tag)
            .map_err(|_| Refusal::BadSignature)?;
        let claims: Claims = serde_json::from_slice(&body)
            .map_err(|e| Refusal::Malformed(format!("claims are not valid: {e}")))?;
        if claims.files_sha256 != files_hash(&claims.files) {
            return Err(Refusal::TamperedFileList);
        }
        Ok(claims)
    }

    fn decode_hex(text: &str) -> Option<Vec<u8>> {
        if text.len() % 2 != 0 {
            return None;
        }
        (0..text.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(text.get(i..i + 2)?, 16).ok())
            .collect()
    }
}

use ticket::{Claims, Refusal};

// ── Which bytes of which file have been read ─────────────────────────────────

/// The byte ranges of one file already sent, merged.
#[derive(Default, Debug)]
struct Coverage {
    spans: Vec<(u64, u64)>,
}

impl Coverage {
    fn add(&mut self, start: u64, end: u64) {
        if end <= start {
            return;
        }
        self.spans.push((start, end));
        self.spans.sort_unstable();
        let mut merged: Vec<(u64, u64)> = Vec::with_capacity(self.spans.len());
        for (s, e) in self.spans.drain(..) {
            match merged.last_mut() {
                Some(last) if s <= last.1 => last.1 = last.1.max(e),
                _ => merged.push((s, e)),
            }
        }
        self.spans = merged;
    }

    fn covers(&self, size: u64) -> bool {
        size == 0 || matches!(self.spans.as_slice(), [(0, end)] if *end >= size)
    }
}

// ── One live serve ───────────────────────────────────────────────────────────

struct Serve {
    key: Vec<u8>,
    node_id: String,
    repo_path: String,
    repo: PathBuf,
    /// The hub the repository is named in, as it is on disk. A linked
    /// repository resolves elsewhere, but its snapshot entries still point at
    /// this hub's shared `blobs/`.
    hub: PathBuf,
    revision: String,
    now: fn() -> i64,
    /// When this serve ends. No ticket outlives it, whatever it claims.
    expires: i64,
    /// Connections still open, from accept to the last byte flushed: a body
    /// being dropped is not its bytes having left, so this is counted per
    /// connection.
    inflight: AtomicUsize,
    idle: Notify,
    state: Mutex<State>,
    /// Set once the file set has been read: no new connection is served.
    closed: AtomicBool,
    finished: Notify,
}

#[derive(Default)]
struct State {
    /// The one ticket this serve honours, once presented.
    claims: Option<Claims>,
    coverage: HashMap<String, Coverage>,
    /// Files read to the end once: reading one again is a replay.
    done: HashSet<String>,
    /// Nonces whose whole file set has been read.
    spent: HashSet<String>,
}

fn unix_now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

impl Serve {
    /// Everything the ticket has to satisfy, against the peer that presented it.
    fn authorize(&self, ticket: &str, peer: Option<&str>, path: &str) -> Result<Claims, Refusal> {
        let claims = ticket::open(&self.key, ticket)?;
        if (self.now)() >= claims.expires.min(self.expires) {
            return Err(Refusal::Expired);
        }
        if claims.src != self.node_id {
            return Err(Refusal::WrongSource);
        }
        if claims.repo_path != self.repo_path || claims.revision != self.revision {
            return Err(Refusal::WrongSnapshot);
        }
        if peer != Some(claims.dest.as_str()) {
            return Err(Refusal::WrongDestination);
        }
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if state.spent.contains(&claims.nonce) {
            return Err(Refusal::Replayed);
        }
        // One ticket per serve: the first presented is the one honoured.
        match &state.claims {
            Some(held) if held.nonce != claims.nonce => return Err(Refusal::Replayed),
            Some(_) => {}
            None => state.claims = Some(claims.clone()),
        }
        if !claims.files.iter().any(|f| f == path) {
            return Err(Refusal::PathNotListed);
        }
        if state.done.contains(path) {
            return Err(Refusal::Replayed);
        }
        Ok(claims)
    }

    /// Record that `[start, end)` of `path` was delivered. When every file has
    /// been read to its end the ticket is spent and the serve finishes.
    fn sent(&self, claims: &Claims, path: &str, size: u64, start: u64, end: u64) {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        let complete = {
            let coverage = state.coverage.entry(path.to_string()).or_default();
            coverage.add(start, end);
            coverage.covers(size)
        };
        if complete {
            state.done.insert(path.to_string());
        }
        if claims.files.iter().all(|f| state.done.contains(f)) {
            state.spent.insert(claims.nonce.clone());
            drop(state);
            self.closed.store(true, Ordering::SeqCst);
            self.finished.notify_one();
        }
    }

    /// Resolve a listed path to a regular file this serve may read.
    ///
    /// Inside the repository directory, or — for the symlink a snapshot entry
    /// is — into the hub's `blobs/`, and nowhere else.
    fn resolve(&self, path: &str) -> Result<PathBuf, (u16, String)> {
        if path.is_empty()
            || path
                .split('/')
                .any(|p| p.is_empty() || p == "." || p == "..")
        {
            return Err((403, "path is not inside the snapshot".into()));
        }
        let entry = self.repo.join("snapshots").join(&self.revision).join(path);
        let real = std::fs::canonicalize(&entry)
            .map_err(|_| (404u16, "the file is not on this node".to_string()))?;
        let repo = std::fs::canonicalize(&self.repo)
            .map_err(|_| (404u16, "the repository is not on this node".to_string()))?;
        let snapshot = repo.join("snapshots").join(&self.revision);
        if !real.starts_with(&snapshot) {
            // A snapshot entry is a link to one blob. It may leave the
            // snapshot only for the blob it names, in a `blobs/` directory of
            // this repository or its hub: not for a file the link's target
            // merely happens to sit beside.
            let named = std::fs::read_link(&entry)
                .ok()
                .and_then(|t| t.file_name().map(|n| n.to_os_string()));
            let in_blobs = real.parent().is_some_and(|dir| {
                dir.file_name().is_some_and(|n| n == "blobs")
                    && (dir == repo.join("blobs") || dir == self.hub.join("blobs"))
            });
            let is_that_blob = named.is_some() && named.as_deref() == real.file_name();
            let finished = real
                .file_name()
                .and_then(|n| n.to_str())
                .is_some_and(|n| !n.ends_with(".incomplete"));
            if !(in_blobs && is_that_blob && finished) {
                return Err((
                    403,
                    "the file resolves outside the snapshot, and is not the blob its entry names"
                        .into(),
                ));
            }
        }
        if !real.is_file() {
            return Err((404, "the file is not on this node".into()));
        }
        Ok(real)
    }
}

// ── The registry of live serves ──────────────────────────────────────────────

struct Live {
    stop: Arc<Notify>,
    task: tokio::task::JoinHandle<()>,
}

/// Every serve this agent has open. Empty is the normal state.
#[derive(Default)]
pub struct Serves {
    live: Arc<Mutex<HashMap<String, Live>>>,
    limits: Limits,
}

/// What keeps one open port from being a way to hold the agent down.
#[derive(Clone, Copy, Debug)]
pub struct Limits {
    /// Authenticated connections, across every listener of a serve. A slot is
    /// taken only after the handshake and the client-certificate check, so a
    /// peer that never authenticates cannot hold one.
    pub max_connections: usize,
    /// Connections still in the handshake (nobody has proven anything yet): a
    /// small cap of their own, over which a connection is dropped at accept.
    pub max_handshakes: usize,
    /// A peer that has not finished its TLS handshake by now is dropped.
    pub handshake: Duration,
    /// A peer that has not sent a whole request head by now is dropped.
    pub header: Duration,
    /// A connection that moves no bytes for this long is dropped.
    pub idle: Duration,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            // Twice the most streams a puller opens (`download::MAX_PARALLEL`),
            // so a reconnect after a resume or a dropped stream finds a slot
            // while the old connection is still timing out.
            max_connections: 2 * super::download::MAX_PARALLEL,
            max_handshakes: 16,
            handshake: Duration::from_secs(5),
            header: Duration::from_secs(10),
            idle: Duration::from_secs(60),
        }
    }
}

/// What a serve needs from this node's identity.
#[derive(Clone)]
pub struct Identity {
    pub node_id: String,
    pub certificate_pem: Vec<u8>,
    pub key_pem: Vec<u8>,
    pub trust_bundle_pem: Vec<u8>,
}

impl Serves {
    /// The same registry with other limits (tests shorten them).
    pub fn with_limits(limits: Limits) -> Self {
        Self {
            live: Arc::default(),
            limits,
        }
    }

    pub fn count(&self) -> usize {
        self.live.lock().unwrap_or_else(|e| e.into_inner()).len()
    }

    /// Open one listener for `request`, or refuse.
    pub async fn start(
        &self,
        request: &ServeSnapshot,
        identity: Identity,
    ) -> Result<SnapshotServed, OpError> {
        self.start_with(request, identity, unix_now, DRAIN).await
    }

    pub async fn start_with(
        &self,
        request: &ServeSnapshot,
        identity: Identity,
        now: fn() -> i64,
        drain: Duration,
    ) -> Result<SnapshotServed, OpError> {
        let addresses = bind_addresses(&request.bind_addresses)?;
        let ttl = request.ttl_seconds;
        if ttl == 0 || ttl > MAX_TTL_SECONDS {
            return Err(refused(&format!(
                "ttl_seconds must be between 1 and {MAX_TTL_SECONDS}"
            )));
        }
        if request.ticket_verifier.len() < 16 {
            return Err(refused("ticket_verifier is missing or too short"));
        }
        if !revision_ok(&request.revision) {
            return Err(refused("revision must name one commit"));
        }
        let repo = cache::expand(&request.repo_path, cache::home_dir().as_deref())
            .map_err(|m| refused(&m))?;
        let (repo, hub) = confined_repo(&repo)?;
        if !repo.join("snapshots").join(&request.revision).is_dir() {
            return Err(OpError::new(
                "FileNotFoundError",
                "that snapshot is not on this node, so there is nothing to serve",
            ));
        }
        let config = Arc::new(server_config(&identity)?);

        // One port: the first address picks it, the rest take the same number.
        let first = tokio::net::TcpListener::bind(SocketAddr::new(addresses[0], 0))
            .await
            .map_err(|e| bind_error(addresses[0], 0, &e))?;
        let port = first.local_addr().map(|a| a.port()).unwrap_or(0);
        let mut listeners = vec![first];
        for address in &addresses[1..] {
            let listener = tokio::net::TcpListener::bind(SocketAddr::new(*address, port))
                .await
                .map_err(|e| bind_error(*address, port, &e))?;
            listeners.push(listener);
        }

        let serve = Arc::new(Serve {
            key: request.ticket_verifier.clone(),
            node_id: identity.node_id.clone(),
            repo_path: request.repo_path.clone(),
            repo,
            hub,
            revision: request.revision.clone(),
            now,
            expires: now() + i64::from(ttl),
            inflight: AtomicUsize::new(0),
            idle: Notify::new(),
            state: Mutex::new(State::default()),
            closed: AtomicBool::new(false),
            finished: Notify::new(),
        });
        let serve_id = random_id();
        let stop = Arc::new(Notify::new());
        let expires = now() + i64::from(ttl);

        let task = tokio::spawn(supervise(
            serve,
            listeners,
            tokio_rustls::TlsAcceptor::from(config),
            Duration::from_secs(u64::from(ttl)),
            drain,
            self.limits,
            Arc::clone(&stop),
            Arc::clone(&self.live),
            serve_id.clone(),
        ));
        self.live
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .insert(serve_id.clone(), Live { stop, task });

        Ok(SnapshotServed {
            serve_id,
            port: u32::from(port),
            expires_unix: expires,
            addresses: addresses.iter().map(IpAddr::to_string).collect(),
        })
    }

    /// Close a serve and wait until its port is closed. `false` when there was
    /// none (already expired or finished), which is not an error.
    pub async fn stop(&self, serve_id: &str) -> bool {
        let live = self
            .live
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(serve_id);
        let Some(live) = live else { return false };
        live.stop.notify_one();
        let _ = live.task.await;
        true
    }
}

/// A bind that fails because the address is not this node's own is said so:
/// the control plane named an address that is not on an interface here.
fn bind_error(address: IpAddr, port: u16, error: &std::io::Error) -> OpError {
    if error.kind() == std::io::ErrorKind::AddrNotAvailable {
        return OpError::new(
            "ValueError",
            format!("{address} is not an address of any interface on this node"),
        );
    }
    OpError::new("OSError", format!("binding {address}:{port}: {error}"))
}

fn refused(message: &str) -> OpError {
    OpError::new("ValueError", message)
}

fn random_id() -> String {
    use rand::RngCore;
    let mut bytes = [0_u8; 8];
    rand::rng().fill_bytes(&mut bytes);
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// A commit id, or at least one plain name: never `.`, `..` or a path.
pub(super) fn revision_ok(revision: &str) -> bool {
    !revision.is_empty()
        && revision != "."
        && revision != ".."
        && revision.len() <= 128
        && revision
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

/// The repository must be a `models--*` directory directly inside its hub: a
/// link sitting in the hub is allowed (see `snapshots::confine`), nothing that
/// escapes through deeper links. Answers the resolved directory and, beside
/// it, the hub as it is on disk, which a linked repository's blob links name.
fn confined_repo(repo: &std::path::Path) -> Result<(PathBuf, PathBuf), OpError> {
    let (_, resolved) = super::snapshots::confine_resolved(repo, &repo.to_string_lossy())?;
    let not_here = || {
        OpError::new(
            "FileNotFoundError",
            "that snapshot is not on this node, so there is nothing to serve",
        )
    };
    // The one resolution `confine_resolved` checked, not a second one.
    let real = resolved.ok_or_else(not_here)?;
    // What is served is read as a hub entry, so it must be shaped like one; a
    // link to a home directory or a half-downloaded target is not.
    if !real.join("snapshots").is_dir() {
        // The same type as a snapshot that is absent: to a caller keyed on the
        // type, a target with no `snapshots/` is a snapshot not here.
        return Err(OpError::new(
            "FileNotFoundError",
            format!(
                "{} has no snapshots here, so it is not a hub entry",
                repo.display()
            ),
        ));
    }
    let hub = repo
        .parent()
        .and_then(|p| std::fs::canonicalize(p).ok())
        .ok_or_else(not_here)?;
    Ok((real, hub))
}

/// The addresses to bind: at least one, none unspecified, no duplicates.
pub fn bind_addresses(listed: &[String]) -> Result<Vec<IpAddr>, OpError> {
    if listed.is_empty() {
        return Err(refused(
            "bind_addresses is empty: a snapshot is never served on every interface",
        ));
    }
    let mut out: Vec<IpAddr> = Vec::new();
    for raw in listed {
        let address: IpAddr = raw
            .trim()
            .trim_matches(['[', ']'])
            .parse()
            .map_err(|_| refused(&format!("{raw:?} is not an IP address")))?;
        // A v4-mapped v6 address is the v4 address it wraps.
        let address = address.to_canonical();
        let broadcast = matches!(address, IpAddr::V4(v4) if v4.is_broadcast());
        if address.is_unspecified() || address.is_multicast() || broadcast {
            return Err(refused(&format!(
                "{address} is not a bindable address: name the address of one interface"
            )));
        }
        if !out.contains(&address) {
            out.push(address);
        }
    }
    Ok(out)
}

// ── TLS ──────────────────────────────────────────────────────────────────────

fn certificates(pem: &[u8]) -> Result<Vec<CertificateDer<'static>>, OpError> {
    CertificateDer::pem_slice_iter(pem)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| OpError::new("RuntimeError", format!("reading a certificate: {e}")))
}

/// The node's private key from its PEM. An empty file is said so, apart from
/// one that does not parse.
pub(crate) fn node_key(pem: &[u8]) -> Result<PrivateKeyDer<'static>, OpError> {
    PrivateKeyDer::from_pem_slice(pem).map_err(|e| match e {
        rustls::pki_types::pem::Error::NoItemsFound => {
            OpError::new("RuntimeError", "the node key file holds no key")
        }
        other => OpError::new("RuntimeError", format!("reading the node key: {other}")),
    })
}

fn server_config(identity: &Identity) -> Result<rustls::ServerConfig, OpError> {
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let mut roots = rustls::RootCertStore::empty();
    for ca in certificates(&identity.trust_bundle_pem)? {
        roots
            .add(ca)
            .map_err(|e| OpError::new("RuntimeError", format!("the trust bundle: {e}")))?;
    }
    // Required, not optional: a connection with no client certificate, or one
    // from another CA, never completes the handshake.
    let verifier = rustls::server::WebPkiClientVerifier::builder_with_provider(
        Arc::new(roots),
        Arc::clone(&provider),
    )
    .build()
    .map_err(|e| OpError::new("RuntimeError", format!("the client verifier: {e}")))?;
    let chain = certificates(&identity.certificate_pem)?;
    let key = node_key(&identity.key_pem)?;
    let mut config = rustls::ServerConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .map_err(|e| OpError::new("RuntimeError", format!("TLS versions: {e}")))?
        .with_client_cert_verifier(verifier)
        .with_single_cert(chain, key)
        .map_err(|e| OpError::new("RuntimeError", format!("the node certificate: {e}")))?;
    config.alpn_protocols = vec![b"http/1.1".to_vec()];
    Ok(config)
}

/// The node id a client certificate's SPIFFE URI names, if it names one.
pub fn node_of_certificate(der: &[u8]) -> Option<String> {
    let (_, cert) = x509_parser::parse_x509_certificate(der).ok()?;
    for ext in cert.extensions() {
        if let x509_parser::extensions::ParsedExtension::SubjectAlternativeName(san) =
            ext.parsed_extension()
        {
            for name in &san.general_names {
                if let x509_parser::extensions::GeneralName::URI(uri) = name {
                    if let Some(id) = uri.strip_prefix(TRUST_DOMAIN_PREFIX) {
                        return Some(id.to_string());
                    }
                }
            }
        }
    }
    None
}

// ── The serving loop ─────────────────────────────────────────────────────────

#[allow(clippy::too_many_arguments)]
async fn supervise(
    serve: Arc<Serve>,
    listeners: Vec<tokio::net::TcpListener>,
    acceptor: tokio_rustls::TlsAcceptor,
    ttl: Duration,
    drain: Duration,
    limits: Limits,
    stop: Arc<Notify>,
    live: Arc<Mutex<HashMap<String, Live>>>,
    serve_id: String,
) {
    enum End {
        Expired,
        Stopped,
        Finished,
    }
    // However this ends, a panic included, the serve is no longer listed.
    let _listed = Listed { live, serve_id };
    let started = tokio::time::Instant::now();
    let connections: Arc<Mutex<JoinSet<()>>> = Arc::new(Mutex::new(JoinSet::new()));
    let permits = Arc::new(tokio::sync::Semaphore::new(limits.max_connections));
    let handshakes = Arc::new(tokio::sync::Semaphore::new(limits.max_handshakes));
    let mut accepts = JoinSet::new();
    for listener in listeners {
        accepts.spawn(accept_loop(
            listener,
            Arc::clone(&serve),
            acceptor.clone(),
            Arc::clone(&connections),
            Arc::clone(&permits),
            Arc::clone(&handshakes),
            limits,
        ));
    }
    let end = tokio::select! {
        _ = tokio::time::sleep(ttl) => End::Expired,
        _ = stop.notified() => End::Stopped,
        _ = serve.finished.notified() => End::Finished,
        // An accept loop never returns, so one that ended panicked. A port
        // nobody answers would hold the peer to its timeout: close it all.
        Some(ended) = accepts.join_next() => {
            tracing::error!("a snapshot serve stopped accepting: {ended:?}");
            End::Stopped
        }
    };
    serve.closed.store(true, Ordering::SeqCst);
    // The listening sockets close here, before anything else.
    accepts.shutdown().await;
    // A response still on its way out is let finish: within what is left of
    // the ticket's life when the file set was read, within a short grace when
    // the time ran out, and not at all when somebody stopped the serve.
    let deadline = match end {
        End::Finished => Some(started + ttl),
        End::Expired => Some(tokio::time::Instant::now() + drain),
        End::Stopped => None,
    };
    if let Some(deadline) = deadline {
        loop {
            let woken = serve.idle.notified();
            tokio::pin!(woken);
            woken.as_mut().enable();
            if serve.inflight.load(Ordering::SeqCst) == 0 {
                break;
            }
            tokio::select! {
                _ = &mut woken => {}
                _ = tokio::time::sleep_until(deadline) => break,
                _ = stop.notified() => break,
            }
        }
    }
    let mut set = std::mem::take(&mut *connections.lock().unwrap_or_else(|e| e.into_inner()));
    set.shutdown().await;
}

/// Takes a serve off the list of live ones when dropped.
struct Listed {
    live: Arc<Mutex<HashMap<String, Live>>>,
    serve_id: String,
}

impl Drop for Listed {
    fn drop(&mut self) {
        self.live
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(&self.serve_id);
    }
}

/// Counts one connection as open until it is dropped, however the task ends.
struct OpenConnection(Arc<Serve>);

impl Drop for OpenConnection {
    fn drop(&mut self) {
        self.0.inflight.fetch_sub(1, Ordering::SeqCst);
        self.0.idle.notify_one();
    }
}

/// An I/O wrapper that fails a read or write which makes no progress for too
/// long: a peer that opens a connection and then says nothing, or stops reading
/// a body, would otherwise hold its slot for ever.
struct IdleTimeout<S> {
    inner: S,
    idle: Duration,
    timer: std::pin::Pin<Box<tokio::time::Sleep>>,
}

impl<S> IdleTimeout<S> {
    fn new(inner: S, idle: Duration) -> Self {
        Self {
            inner,
            idle,
            timer: Box::pin(tokio::time::sleep(idle)),
        }
    }

    fn touch(&mut self) {
        self.timer
            .as_mut()
            .reset(tokio::time::Instant::now() + self.idle);
    }

    fn expired(&mut self, cx: &mut std::task::Context<'_>) -> bool {
        std::future::Future::poll(self.timer.as_mut(), cx).is_ready()
    }
}

fn timed_out() -> std::io::Error {
    std::io::Error::new(std::io::ErrorKind::TimedOut, "the connection was idle")
}

impl<S: tokio::io::AsyncRead + Unpin> tokio::io::AsyncRead for IdleTimeout<S> {
    fn poll_read(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
        buf: &mut tokio::io::ReadBuf<'_>,
    ) -> std::task::Poll<std::io::Result<()>> {
        let before = buf.filled().len();
        match std::pin::Pin::new(&mut self.inner).poll_read(cx, buf) {
            std::task::Poll::Ready(result) => {
                if buf.filled().len() > before {
                    self.touch();
                }
                std::task::Poll::Ready(result)
            }
            std::task::Poll::Pending if self.expired(cx) => {
                std::task::Poll::Ready(Err(timed_out()))
            }
            std::task::Poll::Pending => std::task::Poll::Pending,
        }
    }
}

impl<S: tokio::io::AsyncWrite + Unpin> tokio::io::AsyncWrite for IdleTimeout<S> {
    fn poll_write(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
        data: &[u8],
    ) -> std::task::Poll<std::io::Result<usize>> {
        match std::pin::Pin::new(&mut self.inner).poll_write(cx, data) {
            std::task::Poll::Ready(result) => {
                if matches!(result, Ok(n) if n > 0) {
                    self.touch();
                }
                std::task::Poll::Ready(result)
            }
            std::task::Poll::Pending if self.expired(cx) => {
                std::task::Poll::Ready(Err(timed_out()))
            }
            std::task::Poll::Pending => std::task::Poll::Pending,
        }
    }

    fn poll_flush(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<std::io::Result<()>> {
        std::pin::Pin::new(&mut self.inner).poll_flush(cx)
    }

    fn poll_shutdown(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<std::io::Result<()>> {
        std::pin::Pin::new(&mut self.inner).poll_shutdown(cx)
    }
}

async fn accept_loop(
    listener: tokio::net::TcpListener,
    serve: Arc<Serve>,
    acceptor: tokio_rustls::TlsAcceptor,
    connections: Arc<Mutex<JoinSet<()>>>,
    permits: Arc<tokio::sync::Semaphore>,
    handshakes: Arc<tokio::sync::Semaphore>,
    limits: Limits,
) {
    loop {
        let Ok((stream, _)) = listener.accept().await else {
            // A transient accept error (fd pressure) is not the end of a serve.
            tokio::time::sleep(Duration::from_millis(50)).await;
            continue;
        };
        if serve.closed.load(Ordering::SeqCst) {
            continue;
        }
        // Over the handshake cap, the connection is dropped here, before any
        // TLS work.
        let Ok(handshake_permit) = Arc::clone(&handshakes).try_acquire_owned() else {
            tracing::debug!("a snapshot connection was dropped: too many handshakes");
            continue;
        };
        let permits = Arc::clone(&permits);
        let serve = Arc::clone(&serve);
        let acceptor = acceptor.clone();
        serve.inflight.fetch_add(1, Ordering::SeqCst);
        let open = OpenConnection(Arc::clone(&serve));
        let mut set = connections.lock().unwrap_or_else(|e| e.into_inner());
        // Finished connections are collected so the set does not grow.
        while set.try_join_next().is_some() {}
        set.spawn(async move {
            let _open = open;
            let handshake = tokio::time::timeout(limits.handshake, acceptor.accept(stream));
            let Ok(Ok(tls)) = handshake.await else {
                tracing::debug!("a peer's TLS handshake was refused or timed out");
                return;
            };
            let peer = tls
                .get_ref()
                .1
                .peer_certificates()
                .and_then(|chain| chain.first())
                .and_then(|leaf| node_of_certificate(leaf.as_ref()));
            // The handshake is over and the certificate chains to the CA: now
            // the peer must name a node, and only then does it take a slot.
            drop(handshake_permit);
            if peer.is_none() {
                tracing::debug!("a peer's certificate names no node: dropped");
                return;
            }
            let Ok(_permit) = permits.try_acquire_owned() else {
                tracing::debug!("a snapshot connection was dropped: too many open");
                return;
            };
            let pending: Pending = Arc::default();
            let carried = Arc::clone(&pending);
            let committing = Arc::clone(&serve);
            let service = service_fn(move |request| {
                let serve = Arc::clone(&serve);
                let peer = peer.clone();
                let pending = Arc::clone(&pending);
                async move {
                    Ok::<_, std::convert::Infallible>(handle(serve, peer, pending, request).await)
                }
            });
            let outcome = hyper::server::conn::http1::Builder::new()
                .timer(hyper_util::rt::TokioTimer::new())
                .header_read_timeout(limits.header)
                // One request per connection: nothing sits idle between them.
                .keep_alive(false)
                .serve_connection(TokioIo::new(IdleTimeout::new(tls, limits.idle)), service)
                .await;
            // Delivered means the connection carried the whole body out and
            // closed cleanly. One that broke first leaves its range unspent,
            // so the peer can reconnect and ask for the rest.
            if outcome.is_ok() {
                let done = std::mem::take(&mut *carried.lock().unwrap_or_else(|e| e.into_inner()));
                for (claims, path, size, start, end) in done {
                    committing.sent(&claims, &path, size, start, end);
                }
            }
        });
    }
}

type Body = BoxBody<Bytes, std::io::Error>;

/// Ranges a connection's responses read to their end, committed as delivered
/// only if the connection then finished cleanly.
type Pending = Arc<Mutex<Vec<(Claims, String, u64, u64, u64)>>>;

fn text(status: u16, reason: &str) -> hyper::Response<Body> {
    // A header value is visible ASCII only; the body carries the full text.
    let header: String = reason
        .chars()
        .map(|c| if (' '..='~').contains(&c) { c } else { ' ' })
        .collect();
    let mut response = hyper::Response::new(
        Full::new(Bytes::from(reason.to_string()))
            .map_err(|never| match never {})
            .boxed(),
    );
    *response.status_mut() =
        hyper::StatusCode::from_u16(status).unwrap_or(hyper::StatusCode::INTERNAL_SERVER_ERROR);
    if let Ok(value) = hyper::header::HeaderValue::from_str(&header) {
        response.headers_mut().insert("X-Refusal", value);
    }
    response
}

fn status_of(refusal: &Refusal) -> u16 {
    match refusal {
        Refusal::Malformed(_) | Refusal::BadSignature | Refusal::TamperedFileList => 401,
        Refusal::Expired => 401,
        Refusal::WrongSource | Refusal::WrongSnapshot => 403,
        Refusal::WrongDestination | Refusal::PathNotListed => 403,
        Refusal::Replayed => 410,
    }
}

async fn handle(
    serve: Arc<Serve>,
    peer: Option<String>,
    pending: Pending,
    request: hyper::Request<Incoming>,
) -> hyper::Response<Body> {
    if request.method() != hyper::Method::GET {
        return text(405, "only GET is served");
    }
    let Some(path) = request
        .uri()
        .path()
        .strip_prefix("/v1/read/")
        .map(percent_decode)
    else {
        return text(404, "no such route");
    };
    let ticket = request
        .headers()
        .get("x-snapshot-ticket")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    let claims = match serve.authorize(ticket, peer.as_deref(), &path) {
        Ok(claims) => claims,
        Err(refusal) => {
            tracing::debug!(reason = %refusal.reason(), "a snapshot request was refused");
            return text(status_of(&refusal), &refusal.reason());
        }
    };
    let real = match serve.resolve(&path) {
        Ok(real) => real,
        Err((status, reason)) => return text(status, &reason),
    };
    let size = match std::fs::metadata(&real) {
        Ok(meta) => meta.len(),
        Err(_) => return text(404, "the file is not on this node"),
    };
    let (start, end, partial) = match request
        .headers()
        .get("range")
        .and_then(|v| v.to_str().ok())
        .map(|raw| parse_range(raw, size))
    {
        Some(Some((start, end))) => (start, end, true),
        Some(None) => return text(416, "that range cannot be satisfied"),
        None => (0, size, false),
    };
    let mut file = match tokio::fs::File::open(&real).await {
        Ok(file) => file,
        Err(_) => return text(404, "the file is not on this node"),
    };
    if start > 0 && file.seek(std::io::SeekFrom::Start(start)).await.is_err() {
        return text(500, "could not seek in the file");
    }

    if size == 0 {
        // Nothing to stream: an empty file is delivered once it is served.
        // (an empty body has no bytes to flush, so it is done at once)
        serve.sent(&claims, &path, 0, 0, 0);
        return hyper::Response::builder()
            .status(200)
            .header("Content-Length", "0")
            .body(
                Full::new(Bytes::new())
                    .map_err(|never| match never {})
                    .boxed(),
            )
            .unwrap_or_else(|_| text(500, "could not build the response"));
    }

    /// Owns one response's reading. Dropped when the body is: if every byte was
    /// handed to the connection by then, the range counts as delivered; if the
    /// connection died first it does not, and the file can be asked for again.
    struct Cursor {
        file: tokio::fs::File,
        start: u64,
        at: u64,
        end: u64,
        claims: Claims,
        path: String,
        size: u64,
        pending: Pending,
        /// A read error or a premature EOF: never counted as delivered.
        failed: bool,
    }
    impl Drop for Cursor {
        fn drop(&mut self) {
            if self.at >= self.end && !self.failed {
                self.pending
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .push((
                        self.claims.clone(),
                        self.path.clone(),
                        self.size,
                        self.start,
                        self.end,
                    ));
            }
        }
    }
    let cursor = Cursor {
        file,
        start,
        at: start,
        end,
        claims,
        path,
        size,
        pending,
        failed: false,
    };
    let stream = futures_util::stream::unfold(cursor, |mut c| async move {
        if c.at >= c.end {
            return None;
        }
        let want = ((c.end - c.at) as usize).min(CHUNK);
        let mut buffer = vec![0_u8; want];
        match c.file.read(&mut buffer).await {
            Ok(0) => {
                let error = std::io::Error::new(
                    std::io::ErrorKind::UnexpectedEof,
                    "the file is shorter than it was",
                );
                c.failed = true;
                c.at = c.end;
                Some((Err(error), c))
            }
            Ok(n) => {
                buffer.truncate(n);
                // Counted as delivered by the guard, when the body is dropped.
                c.at += n as u64;
                Some((Ok(Frame::data(Bytes::from(buffer))), c))
            }
            Err(error) => {
                c.failed = true;
                c.at = c.end;
                Some((Err(error), c))
            }
        }
    });

    let mut response = hyper::Response::builder()
        .status(if partial { 206 } else { 200 })
        .header("Content-Length", (end - start).to_string())
        .header("Accept-Ranges", "bytes");
    if partial {
        response = response.header(
            "Content-Range",
            format!("bytes {start}-{}/{size}", end.saturating_sub(1)),
        );
    }
    response
        .body(StreamBody::new(stream).boxed())
        .unwrap_or_else(|_| text(500, "could not build the response"))
}

/// `bytes=a-b`, `bytes=a-` or `bytes=-n`, as a half-open `[start, end)`.
fn parse_range(raw: &str, size: u64) -> Option<(u64, u64)> {
    let spec = raw.trim().strip_prefix("bytes=")?;
    if spec.contains(',') {
        return None;
    }
    let (from, to) = spec.split_once('-')?;
    let (start, end) = if from.is_empty() {
        let n: u64 = to.parse().ok()?;
        (size.saturating_sub(n), size)
    } else {
        let start: u64 = from.parse().ok()?;
        let end = if to.is_empty() {
            size
        } else {
            to.parse::<u64>().ok()?.checked_add(1)?.min(size)
        };
        (start, end)
    };
    (start < size && start < end).then_some((start, end))
}

fn percent_decode(raw: &str) -> String {
    fn hex(byte: u8) -> Option<u8> {
        match byte {
            b'0'..=b'9' => Some(byte - b'0'),
            b'a'..=b'f' => Some(byte - b'a' + 10),
            b'A'..=b'F' => Some(byte - b'A' + 10),
            _ => None,
        }
    }
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let (Some(hi), Some(lo)) = (hex(bytes[i + 1]), hex(bytes[i + 2])) {
                out.push(hi << 4 | lo);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    #[test]
    fn ranges_are_half_open_and_clamped() {
        assert_eq!(parse_range("bytes=0-", 10), Some((0, 10)));
        assert_eq!(parse_range("bytes=2-4", 10), Some((2, 5)));
        assert_eq!(parse_range("bytes=5-99", 10), Some((5, 10)));
        assert_eq!(parse_range("bytes=-3", 10), Some((7, 10)));
        assert_eq!(parse_range("bytes=10-", 10), None);
        assert_eq!(parse_range("bytes=0-1,3-4", 10), None);
        assert_eq!(parse_range("items=0-1", 10), None);
    }

    #[test]
    fn coverage_needs_every_byte_once() {
        let mut c = Coverage::default();
        c.add(50, 100);
        assert!(!c.covers(100));
        c.add(0, 50);
        assert!(c.covers(100));
        assert!(Coverage::default().covers(0));
    }

    #[test]
    fn percent_decoding_round_trips_a_path() {
        assert_eq!(percent_decode("a%20b%2Bc/d"), "a b+c/d");
        assert_eq!(percent_decode("100%"), "100%");
    }

    #[test]
    fn an_empty_or_unspecified_bind_list_is_refused() {
        assert!(bind_addresses(&[]).is_err());
        assert!(bind_addresses(&["0.0.0.0".into()]).is_err());
        assert!(bind_addresses(&["10.0.0.1".into(), "::".into()]).is_err());
        assert!(bind_addresses(&["not an address".into()]).is_err());
        assert_eq!(
            bind_addresses(&["10.0.0.1".into(), "10.0.0.1".into()])
                .unwrap()
                .len(),
            1
        );
    }

    fn claims() -> Claims {
        let files = vec!["a.json".to_string(), "w.bin".to_string()];
        Claims {
            dest: "dest".into(),
            src: "src".into(),
            repo_path: "~/.cache/huggingface/hub/models--o--n".into(),
            revision: "rev".into(),
            files_sha256: ticket::files_hash(&files),
            files,
            expires: 2_000_000_000,
            nonce: "n1".into(),
        }
    }

    const KEY: &[u8] = b"0123456789abcdef0123456789abcdef";

    #[test]
    fn a_ticket_round_trips_and_a_tampered_one_does_not() {
        let t = ticket::encode(KEY, &claims());
        assert_eq!(ticket::open(KEY, &t).unwrap(), claims());
        assert_eq!(
            ticket::open(b"another key entirely!", &t),
            Err(Refusal::BadSignature)
        );
        // A flipped MAC.
        let mut flipped = t.clone();
        let last = flipped.pop().unwrap();
        flipped.push(if last == '0' { '1' } else { '0' });
        assert_eq!(ticket::open(KEY, &flipped), Err(Refusal::BadSignature));
        assert!(matches!(
            ticket::open(KEY, "garbage"),
            Err(Refusal::Malformed(_))
        ));
    }

    #[test]
    fn a_changed_file_list_fails_the_signature_or_the_hash() {
        // Re-encoding claims whose list was edited but whose hash was not.
        let mut edited = claims();
        edited.files.push("extra.bin".into());
        let t = ticket::encode(KEY, &edited);
        assert_eq!(ticket::open(KEY, &t), Err(Refusal::TamperedFileList));
    }

    /// A ticket the control plane's Python minted (`spark_pulse/tools/snapshot_ticket.py`
    /// with the same inputs): the two sides agree on the canonical string.
    #[test]
    fn a_ticket_minted_by_the_control_plane_opens_here() {
        const GOLDEN: &str = "v1.eyJkZXN0IjoiZGVzdC1ub2RlIiwic3JjIjoic3JjLW5vZGUiLCJyZXBvX3BhdGgiOiJ-Ly5jYWNoZS9odWdnaW5nZmFjZS9odWIvbW9kZWxzLS1vLS1uIiwicmV2aXNpb24iOiJyZXYwIiwiZmlsZXMiOlsic3ViL3cuYmluIiwiYS5qc29uIl0sImZpbGVzX3NoYTI1NiI6Ijc1MzFhYTNhYjNiMzc4NGUwYTVmZjkwNDcxNTNmZmY4NzJiNjg4ODQ1ZGU3ZDg3NDcwNDBjYTc2NWZkZDRiYTUiLCJleHBpcmVzIjoyMDAwMDAwNjAwLCJub25jZSI6Im5vbmNlLWdvbGRlbiJ9.e10467947df1f04d573fa504489e303d71c3243fd6c614f5dd7c03bbdf6d9bea";
        let claims = ticket::open(b"0123456789abcdef0123456789abcdef", GOLDEN).unwrap();
        assert_eq!(claims.dest, "dest-node");
        assert_eq!(claims.src, "src-node");
        assert_eq!(claims.repo_path, "~/.cache/huggingface/hub/models--o--n");
        assert_eq!(claims.revision, "rev0");
        assert_eq!(claims.files, vec!["sub/w.bin", "a.json"]);
        assert_eq!(claims.expires, 2_000_000_600);
        assert_eq!(claims.nonce, "nonce-golden");
    }

    fn serve_for(dir: &Path) -> Serve {
        Serve {
            key: KEY.to_vec(),
            node_id: "src".into(),
            repo_path: "~/.cache/huggingface/hub/models--o--n".into(),
            repo: dir.to_path_buf(),
            hub: std::fs::canonicalize(dir.parent().unwrap()).unwrap(),
            revision: "rev".into(),
            now: || 1_000,
            expires: i64::MAX,
            inflight: AtomicUsize::new(0),
            idle: Notify::new(),
            state: Mutex::new(State::default()),
            closed: AtomicBool::new(false),
            finished: Notify::new(),
        }
    }

    #[test]
    fn authorize_names_each_reason() {
        let dir = tempfile::tempdir().unwrap();
        let serve = serve_for(dir.path());
        let ok = ticket::encode(KEY, &claims());
        assert!(serve.authorize(&ok, Some("dest"), "a.json").is_ok());

        let reason = |ticket: &str, peer: Option<&str>, path: &str| {
            serve.authorize(ticket, peer, path).unwrap_err()
        };
        assert_eq!(
            reason(&ok, Some("someone-else"), "a.json"),
            Refusal::WrongDestination
        );
        assert_eq!(reason(&ok, None, "a.json"), Refusal::WrongDestination);
        assert_eq!(
            reason(&ok, Some("dest"), "other.bin"),
            Refusal::PathNotListed
        );
        assert_eq!(
            reason(&ok, Some("dest"), "../w.bin"),
            Refusal::PathNotListed
        );

        let mut c = claims();
        c.expires = 999;
        assert_eq!(
            reason(&ticket::encode(KEY, &c), Some("dest"), "a.json"),
            Refusal::Expired
        );
        let mut c = claims();
        c.src = "elsewhere".into();
        assert_eq!(
            reason(&ticket::encode(KEY, &c), Some("dest"), "a.json"),
            Refusal::WrongSource
        );
        let mut c = claims();
        c.revision = "other".into();
        assert_eq!(
            reason(&ticket::encode(KEY, &c), Some("dest"), "a.json"),
            Refusal::WrongSnapshot
        );
        // A second, different ticket on the same serve is not honoured.
        let mut c = claims();
        c.nonce = "n2".into();
        assert_eq!(
            reason(&ticket::encode(KEY, &c), Some("dest"), "a.json"),
            Refusal::Replayed
        );
    }

    #[test]
    fn a_ticket_is_spent_when_its_file_set_has_been_read() {
        let dir = tempfile::tempdir().unwrap();
        let serve = serve_for(dir.path());
        let t = ticket::encode(KEY, &claims());
        let c = serve.authorize(&t, Some("dest"), "a.json").unwrap();
        serve.sent(&c, "a.json", 10, 0, 10);
        assert!(!serve.closed.load(Ordering::SeqCst));
        // That file is read; reading it again is a replay.
        assert_eq!(
            serve.authorize(&t, Some("dest"), "a.json").unwrap_err(),
            Refusal::Replayed
        );
        serve.sent(&c, "w.bin", 4, 0, 4);
        assert!(
            serve.closed.load(Ordering::SeqCst),
            "the whole set was read"
        );
        assert_eq!(
            serve.authorize(&t, Some("dest"), "w.bin").unwrap_err(),
            Refusal::Replayed
        );
    }

    #[test]
    fn a_repository_may_be_a_link_in_the_hub_but_not_a_chain_of_them() {
        use std::os::unix::fs::symlink;
        let tmp = tempfile::tempdir().unwrap();
        let hub = tmp.path().join("hub");
        std::fs::create_dir_all(&hub).unwrap();
        let moved = tmp.path().join("disk2/models--o--n");
        std::fs::create_dir_all(moved.join("snapshots")).unwrap();
        symlink(&moved, hub.join("models--o--n")).unwrap();
        let (resolved, named_hub) = confined_repo(&hub.join("models--o--n")).unwrap();
        assert_eq!(resolved, std::fs::canonicalize(&moved).unwrap());
        assert_eq!(named_hub, std::fs::canonicalize(&hub).unwrap());
        symlink(hub.join("models--o--n"), hub.join("models--o--hop")).unwrap();
        assert!(confined_repo(&hub.join("models--o--hop")).is_err());
        // Serving a link to something that is not shaped like a hub entry
        // (here a half-downloaded target) is refused.
        let elsewhere = tmp.path().join("home");
        std::fs::create_dir_all(elsewhere.join("blobs")).unwrap();
        std::fs::write(elsewhere.join("blobs/x.incomplete"), "x").unwrap();
        symlink(&elsewhere, hub.join("models--o--home")).unwrap();
        let error = confined_repo(&hub.join("models--o--home")).unwrap_err();
        assert!(
            error.message.contains("no snapshots here"),
            "{}",
            error.message
        );
        // Outside any hub, a repository is refused whatever it is.
        assert!(confined_repo(&moved).is_err());
    }

    #[test]
    fn a_symlink_may_leave_the_repository_only_into_the_hubs_blobs() {
        use std::os::unix::fs::symlink;
        let dir = tempfile::tempdir().unwrap();
        let hub = dir.path().join("hub");
        let repo = hub.join("models--o--n");
        let snapshot = repo.join("snapshots/rev");
        std::fs::create_dir_all(&snapshot).unwrap();
        std::fs::create_dir_all(hub.join("blobs/ab")).unwrap();
        std::fs::write(hub.join("blobs/ab/shared"), b"xet").unwrap();
        std::fs::write(hub.join("blobs/flat"), b"flat").unwrap();
        std::fs::create_dir_all(repo.join("blobs")).unwrap();
        std::fs::write(repo.join("blobs/own"), b"own").unwrap();
        let outside = dir.path().join("secret");
        std::fs::write(&outside, b"nope").unwrap();

        symlink("../../blobs/own", snapshot.join("own.bin")).unwrap();
        symlink("../../../blobs/flat", snapshot.join("shared.bin")).unwrap();
        // Not a blob the entry names: a nested path, and a link to a link.
        symlink("../../../blobs/ab/shared", snapshot.join("nested.bin")).unwrap();
        symlink("own.bin", snapshot.join("chain.bin")).unwrap();
        symlink(&outside, snapshot.join("escape.bin")).unwrap();
        symlink("/etc/passwd", snapshot.join("passwd")).unwrap();
        std::fs::create_dir_all(snapshot.join("sub")).unwrap();
        symlink("../../../../../secret", snapshot.join("sub/up.bin")).unwrap();

        let serve = serve_for(&repo);
        assert!(serve.resolve("own.bin").is_ok());
        assert!(serve.resolve("shared.bin").is_ok());
        assert_eq!(serve.resolve("nested.bin").unwrap_err().0, 403);
        assert_eq!(serve.resolve("chain.bin").unwrap_err().0, 403);
        assert_eq!(serve.resolve("escape.bin").unwrap_err().0, 403);
        assert_eq!(serve.resolve("passwd").unwrap_err().0, 403);
        assert_eq!(serve.resolve("sub/up.bin").unwrap_err().0, 403);
        assert_eq!(serve.resolve("../x").unwrap_err().0, 403);
        assert_eq!(serve.resolve("missing").unwrap_err().0, 404);
    }

    #[test]
    fn a_linked_repository_still_reads_the_blobs_of_the_hub_it_is_named_in() {
        use std::os::unix::fs::symlink;
        let dir = tempfile::tempdir().unwrap();
        let hub = dir.path().join("hub");
        std::fs::create_dir_all(hub.join("blobs")).unwrap();
        std::fs::write(hub.join("blobs/shared"), b"shared").unwrap();
        // The repository lives on "another disk" and is linked into the hub.
        let moved = dir.path().join("disk2/models--o--n");
        let snapshot = moved.join("snapshots/rev");
        std::fs::create_dir_all(&snapshot).unwrap();
        std::fs::create_dir_all(moved.join("blobs")).unwrap();
        std::fs::write(moved.join("blobs/own"), b"own").unwrap();
        symlink(&moved, hub.join("models--o--n")).unwrap();
        symlink(hub.join("blobs/shared"), snapshot.join("shared.bin")).unwrap();
        symlink("../../blobs/own", snapshot.join("own.bin")).unwrap();
        let secret = dir.path().join("secret");
        std::fs::write(&secret, b"nope").unwrap();
        symlink(&secret, snapshot.join("escape.bin")).unwrap();

        let (repo, named_hub) = confined_repo(&hub.join("models--o--n")).unwrap();
        let mut serve = serve_for(&repo);
        serve.hub = named_hub;
        assert!(serve.resolve("shared.bin").is_ok());
        assert!(serve.resolve("own.bin").is_ok());
        assert_eq!(serve.resolve("escape.bin").unwrap_err().0, 403);
    }

    #[test]
    fn percent_decoding_checks_its_hex_digits_on_bytes() {
        assert_eq!(percent_decode("a%2Fb"), "a/b");
        // Not hex, a multi-byte character where the digits would be, a short tail.
        assert_eq!(percent_decode("%zz"), "%zz");
        assert_eq!(percent_decode("%é"), "%é");
        assert_eq!(percent_decode("%4"), "%4");
        assert_eq!(percent_decode("é%41"), "éA");
    }

    #[test]
    fn a_bind_address_is_canonical_and_never_broadcast_or_multicast() {
        let ok = bind_addresses(&["::ffff:10.0.0.1".into()]).unwrap();
        assert_eq!(ok, vec!["10.0.0.1".parse::<IpAddr>().unwrap()]);
        assert!(bind_addresses(&["255.255.255.255".into()]).is_err());
        assert!(bind_addresses(&["224.0.0.1".into()]).is_err());
        assert!(bind_addresses(&["ff02::1".into()]).is_err());
        assert!(bind_addresses(&["::ffff:0.0.0.0".into()]).is_err());
    }

    #[test]
    fn a_revision_is_one_plain_name() {
        assert!(revision_ok(&"a".repeat(40)));
        for bad in ["", ".", "..", "a/b", "a\\b", "a b", "../x"] {
            assert!(!revision_ok(bad), "{bad:?}");
        }
    }

    #[test]
    fn a_ticket_cannot_outlive_its_serve() {
        let dir = tempfile::tempdir().unwrap();
        let mut serve = serve_for(dir.path());
        serve.expires = 900;
        let t = ticket::encode(KEY, &claims());
        assert_eq!(
            serve.authorize(&t, Some("dest"), "a.json").unwrap_err(),
            Refusal::Expired
        );
    }

    #[test]
    fn a_refusal_header_is_visible_ascii() {
        let response = text(403, "bad\r\nthing \u{e9}\u{0}");
        let value = response.headers().get("x-refusal").unwrap();
        assert!(value.as_bytes().iter().all(|b| (b' '..=b'~').contains(b)));
    }
}
