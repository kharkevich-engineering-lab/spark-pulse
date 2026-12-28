//! The agent's side of the privileged helper (#249).
//!
//! The agent is a **dumb relay**. The control plane names the unit; the agent
//! connects to that unit's socket, sends the bytes it was given and returns the
//! bytes that come back. It never looks inside a `HelperRequest`, so a new
//! action is a proto and helper change with no agent release, and the authority
//! to act is the helper's alone (it checks the peer's uid, every time).
//!
//! The framing, the generated messages and the read timeout are the helper
//! crate's own (`spark_pulse_helper::client` and `::proto`), so the two cannot
//! drift. The client semantics carry over exactly:
//!
//! * `Ok(None)` (the helper closed the connection without a reply) is a
//!   refusal, because that is what the helper's peer check does.
//! * A read that times out means **the outcome is unknown**: the request may
//!   have been acted on. It is reported as `HelperTimeout`, never as an
//!   unavailable unit.
//! * The wait for a reply is `client::read_timeout()`: the registry's longest
//!   action timeout plus a margin, so the helper's own timeout reply is what a
//!   slow action produces.
//!
//! Blocking socket calls: every entry point here runs under `spawn_blocking`.

use std::io::ErrorKind;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use prost::Message;
use spark_pulse_helper::client::Phase;
use spark_pulse_helper::proto as hp;
use spark_pulse_helper::{client, server, PROTOCOL_VERSION};

use crate::proto::{unit_status::State, HelperAnswer, HelperStatus, InvokeHelper, UnitStatus};

use super::OpError;

/// How long the agent waits to connect. A unix connect answers at once unless
/// the unit's backlog is full, which is the unit being stuck.
pub const CONNECT_TIMEOUT: Duration = Duration::from_secs(3);

/// How long a `Hello` may take. It does no work, so this is generous.
pub const HELLO_TIMEOUT: Duration = Duration::from_secs(5);

/// A cached status is reused for one heartbeat interval.
pub const STATUS_TTL: Duration = Duration::from_secs(5);

/// Where the installer (#250) puts the helper binary; its presence is what
/// tells a stopped unit from one that was never installed. Defined once, in the
/// helper crate, and tied to the Python side by `tests/test_helper_binary_path.py`.
pub use spark_pulse_helper::INSTALLED_BINARY;

/// The `CommandFailure.type` names: interop surface with
/// `spark_pulse/tools/helper.py`.
pub const UNAVAILABLE: &str = "HelperUnavailable";

/// The request was never delivered: the connect (or the write of the frame)
/// failed, so the helper cannot have acted on it. It is the one kind a caller
/// may answer by doing the work another way; everything else (`HelperTimeout`,
/// a close with no reply, an answer that is not one) leaves open that it did.
pub const NOT_DELIVERED: &str = "HelperNotDelivered";

/// Did this `invoke` error prove the request never reached the helper?
pub fn never_reached(error: &OpError) -> bool {
    error.kind == NOT_DELIVERED
}

/// Is the helper unavailable, by this error kind: either it could not be
/// connected to (`HelperNotDelivered`) or it closed without a reply
/// (`HelperUnavailable`)? The one predicate for "use another way, or say so";
/// a timeout or a protocol error is not it (the outcome is unknown).
pub fn is_unavailable(kind: &str) -> bool {
    kind == UNAVAILABLE || kind == NOT_DELIVERED
}
pub const TIMEOUT: &str = "HelperTimeout";
pub const PROTOCOL: &str = "HelperProtocolError";

/// Where each unit's socket is, and the installed binary. Tests point it at a
/// scratch directory.
#[derive(Debug, Clone)]
pub struct Paths {
    pub serve: PathBuf,
    pub actions: PathBuf,
    pub caches: PathBuf,
    pub binary: PathBuf,
}

impl Default for Paths {
    fn default() -> Self {
        Self {
            serve: server::default_runtime_dir(hp::Unit::Serve)
                .join(server::socket_name(hp::Unit::Serve)),
            actions: server::default_runtime_dir(hp::Unit::Actions)
                .join(server::socket_name(hp::Unit::Actions)),
            caches: server::default_runtime_dir(hp::Unit::Caches)
                .join(server::socket_name(hp::Unit::Caches)),
            binary: PathBuf::from(INSTALLED_BINARY),
        }
    }
}

impl Paths {
    /// The socket of a concrete unit; `None` for `UNIT_UNSPECIFIED`, which is
    /// not a place a request can go.
    pub fn socket(&self, unit: hp::Unit) -> Option<&Path> {
        match unit {
            hp::Unit::Serve => Some(&self.serve),
            hp::Unit::Actions => Some(&self.actions),
            hp::Unit::Caches => Some(&self.caches),
            hp::Unit::Unspecified => None,
        }
    }
}

/// Why a unit cannot be reached, as a state and a reason.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Unreachable {
    pub state: State,
    pub detail: String,
}

/// Classify a failed connect, send or read against `socket`.
///
/// ENOENT is *absent* unless the helper binary is installed, in which case the
/// unit is merely stopped; a refused connection is a socket nobody listens on;
/// EACCES is the socket's group mode keeping this uid out.
fn classify(error: &std::io::Error, socket: &Path, binary: &Path) -> Unreachable {
    use State::*;
    let (state, detail) = match error.kind() {
        ErrorKind::NotFound => {
            if binary.exists() {
                (
                    Stopped,
                    format!(
                        "{} does not exist; the helper is installed but its socket is not up",
                        socket.display()
                    ),
                )
            } else {
                (
                    Absent,
                    format!(
                        "{} does not exist and {} is not installed",
                        socket.display(),
                        binary.display()
                    ),
                )
            }
        }
        ErrorKind::ConnectionRefused => (
            Stopped,
            format!("nothing is listening on {}", socket.display()),
        ),
        ErrorKind::PermissionDenied => (
            Refused,
            format!("{} is not open to this agent's user", socket.display()),
        ),
        ErrorKind::TimedOut | ErrorKind::WouldBlock => (
            Stopped,
            format!("{} did not answer in time", socket.display()),
        ),
        ErrorKind::InvalidData => (Incompatible, error.to_string()),
        _ => (Unknown, format!("{}: {error}", socket.display())),
    };
    Unreachable { state, detail }
}

fn is_timeout(error: &std::io::Error) -> bool {
    matches!(error.kind(), ErrorKind::TimedOut | ErrorKind::WouldBlock)
}

/// What one request/reply exchange came to, with the phase a failure happened
/// in: a connect or write failure means nothing was acted on, a read failure
/// means the request was written and **the outcome is unknown**.
enum Relay {
    Reply(Vec<u8>),
    Closed,
    Connect(std::io::Error),
    Write(std::io::Error),
    Read(std::io::Error),
}

/// Connect within [`CONNECT_TIMEOUT`] (non-blocking, nothing left behind on a
/// timeout), then write the request and wait `read` for the reply.
fn relay(socket: &Path, body: &[u8], read: Duration) -> Relay {
    let mut stream = match client::connect(socket, CONNECT_TIMEOUT) {
        Ok(stream) => stream,
        Err(e) => return Relay::Connect(e),
    };
    match client::exchange(&mut stream, body, read) {
        Ok(Some(reply)) => Relay::Reply(reply),
        Ok(None) => Relay::Closed,
        Err((Phase::Write, e)) => Relay::Write(e),
        Err((Phase::Read, e)) => Relay::Read(e),
    }
}

fn hello_bytes() -> Vec<u8> {
    hp::HelperRequest {
        id: 1,
        action: Some(hp::helper_request::Action::Hello(hp::Hello {})),
    }
    .encode_to_vec()
}

/// A `Hello` to one unit, classified.
pub fn probe(paths: &Paths, unit: hp::Unit) -> UnitStatus {
    let mut status = UnitStatus {
        unit: unit as i32,
        state: State::Unknown as i32,
        ..Default::default()
    };
    let Some(socket) = paths.socket(unit) else {
        status.detail = "no such unit".to_string();
        return status;
    };
    let set = |status: &mut UnitStatus, state: State, detail: String| {
        status.state = state as i32;
        status.detail = detail;
    };
    let body = match relay(socket, &hello_bytes(), HELLO_TIMEOUT) {
        Relay::Reply(body) => body,
        Relay::Closed => {
            set(
                &mut status,
                State::Refused,
                "the helper closed the connection without a reply: this agent's user is not the one it serves".to_string(),
            );
            return status;
        }
        // A unit that took the connection and then said nothing is not a
        // stopped one: its state is not known.
        Relay::Read(e) if is_timeout(&e) => {
            set(
                &mut status,
                State::Unknown,
                format!(
                    "{} accepted the connection and did not answer a Hello within {}s",
                    socket.display(),
                    HELLO_TIMEOUT.as_secs()
                ),
            );
            return status;
        }
        Relay::Connect(e) | Relay::Write(e) | Relay::Read(e) => {
            let why = classify(&e, socket, &paths.binary);
            set(&mut status, why.state, why.detail);
            return status;
        }
    };
    let reply = match hp::HelperReply::decode(body.as_slice()) {
        Ok(reply) => reply,
        Err(e) => {
            set(
                &mut status,
                State::Incompatible,
                format!("the helper's reply does not decode: {e}"),
            );
            return status;
        }
    };
    match reply.outcome {
        Some(hp::helper_reply::Outcome::Hello(hello)) => {
            status.version = hello.helper_version;
            status.binary_sha256 = hello.binary_sha256;
            status.protocol_version = hello.protocol_version;
            status.capabilities = hello.capabilities;
            status.unavailable = hello.unavailable;
            status.update_mode = hello.update_mode;
            if hello.protocol_version != PROTOCOL_VERSION {
                let detail = format!(
                    "the helper speaks protocol {}, this agent speaks {PROTOCOL_VERSION}",
                    hello.protocol_version
                );
                set(&mut status, State::Incompatible, detail);
            } else if hello.unit != unit as i32 {
                let detail = format!(
                    "the socket for {} answered as unit {}",
                    unit.as_str_name(),
                    hello.unit
                );
                set(&mut status, State::Incompatible, detail);
            } else {
                set(&mut status, State::Running, String::new());
            }
        }
        Some(hp::helper_reply::Outcome::Failure(failure))
            if failure.kind == hp::FailureKind::Refused as i32 =>
        {
            set(&mut status, State::Refused, failure.detail);
        }
        other => {
            set(
                &mut status,
                State::Incompatible,
                format!("the helper answered a Hello with {other:?}"),
            );
        }
    }
    status
}

/// Every unit this platform runs, each probed and classified on its own. A
/// Mac's helper has only `actions` (#532): it reports no other.
pub fn status(paths: &Paths) -> HelperStatus {
    HelperStatus {
        units: spark_pulse_helper::units::on_host()
            .iter()
            .map(|def| probe(paths, def.unit))
            .collect(),
    }
}

/// A `Hello`, asked again once if the unit hangs up on it: a unit at its
/// connection limit closes a connection just as one that refuses this user
/// does, and only a second refusal in a row is read as one.
fn probe_hello(socket: &Path) -> Relay {
    match relay(socket, &hello_bytes(), HELLO_TIMEOUT) {
        Relay::Closed => {
            std::thread::sleep(Duration::from_millis(200));
            relay(socket, &hello_bytes(), HELLO_TIMEOUT)
        }
        other => other,
    }
}

/// Whether this request may change the node: anything but the protocol's own
/// reads. One that does not decode is treated as if it does.
fn changes_something(request: &[u8]) -> bool {
    use hp::helper_request::Action;
    !matches!(
        hp::HelperRequest::decode(request)
            .ok()
            .and_then(|r| r.action),
        Some(
            Action::Hello(_)
                | Action::Ping(_)
                | Action::PollEvents(_)
                | Action::ReadStallSummaries(_)
        )
    )
}

/// Relay one encoded request to `req.unit`'s socket; the encoded reply back.
pub fn invoke(paths: &Paths, req: &InvokeHelper) -> Result<HelperAnswer, OpError> {
    let unit = hp::Unit::try_from(req.unit).unwrap_or(hp::Unit::Unspecified);
    let Some(socket) = paths.socket(unit) else {
        return Err(OpError::new(
            "ValueError",
            "invoke_helper names no unit: it is SERVE, ACTIONS or CACHES",
        ));
    };
    if req.request.len() > server::MAX_FRAME {
        return Err(OpError::new(
            "ValueError",
            format!(
                "a request of {} bytes is over the {} byte limit",
                req.request.len(),
                server::MAX_FRAME
            ),
        ));
    }
    let read = client::read_timeout_for(&req.request);
    let unavailable = |e: &std::io::Error| {
        let why = classify(e, socket, &paths.binary);
        OpError::new(
            NOT_DELIVERED,
            format!("{}: {}", why.state.as_str_name(), why.detail),
        )
    };
    // A `Hello` first, on its own connection, **before** a request that changes
    // something is sent (a read, or a Hello itself, has nothing at stake).
    // What it answers is the only thing that can say a refusal is a refusal: a
    // helper that hangs up on a Hello never read anything, so nothing sent
    // after is at stake. A hang-up *after* the request was written is the same
    // for a crashed unit and for a connection cap, and is unknown.
    match if changes_something(&req.request) {
        probe_hello(socket)
    } else {
        Relay::Reply(Vec::new())
    } {
        Relay::Reply(_) => {}
        Relay::Closed => {
            return Err(OpError::new(
                UNAVAILABLE,
                "REFUSED: the helper closed the connection on a Hello, twice, without a reply: \
                 it serves another user than this agent's, or it is at its connection limit; \
                 nothing was sent",
            ))
        }
        Relay::Read(e) if e.kind() == ErrorKind::InvalidData => {
            return Err(OpError::new(PROTOCOL, format!("INCOMPATIBLE: {e}")))
        }
        // Not answering a Hello: nothing of the request was sent.
        Relay::Connect(e) | Relay::Write(e) | Relay::Read(e) => return Err(unavailable(&e)),
    }
    match relay(socket, &req.request, read) {
        Relay::Reply(reply) => Ok(HelperAnswer { reply }),
        // Hung up after the request was written, after a Hello was answered:
        // the unit may have been mid-request, so the outcome is unknown.
        Relay::Closed => Err(OpError::new(
            TIMEOUT,
            format!(
                "the {} unit closed the connection without a reply; the request may have been carried out, so the outcome is unknown",
                unit.as_str_name(),
            ),
        )),
        // Nothing was sent: the unit is unavailable, the request not acted on.
        Relay::Connect(e) | Relay::Write(e) => Err(unavailable(&e)),
        Relay::Read(e) if e.kind() == ErrorKind::InvalidData => {
            Err(OpError::new(PROTOCOL, format!("INCOMPATIBLE: {e}")))
        }
        // Written, and no reply: the request may have been carried out.
        Relay::Read(e) => Err(OpError::new(
            TIMEOUT,
            format!(
                "the {} unit did not answer ({e}) within {}s; the request may have been carried out, so the outcome is unknown",
                unit.as_str_name(),
                read.as_secs()
            ),
        )),
    }
}

/// One `ReadStallSummaries` to the `serve` unit (#256): the reclaim and
/// compaction stalls of the last minute, or **why there are none**. The reason
/// is the helper's own when its probe is not attached, and the transport's when
/// there is no helper to ask; either way the caller reports it rather than a
/// zero.
pub fn read_stalls(paths: &Paths, stall_event_ms: u32) -> Result<hp::StallSummaries, String> {
    let request = hp::HelperRequest {
        id: 1,
        action: Some(hp::helper_request::Action::ReadStallSummaries(
            hp::ReadStallSummaries { stall_event_ms },
        )),
    }
    .encode_to_vec();
    let invoke = InvokeHelper {
        unit: hp::Unit::Serve as i32,
        request,
    };
    let answer = self::invoke(paths, &invoke).map_err(|e| e.message)?;
    match hp::HelperReply::decode(answer.reply.as_slice()) {
        Ok(hp::HelperReply {
            outcome: Some(hp::helper_reply::Outcome::Stalls(stalls)),
            ..
        }) => {
            if stalls.unavailable.is_empty() {
                Ok(stalls)
            } else {
                Err(stalls.unavailable)
            }
        }
        Ok(hp::HelperReply {
            outcome: Some(hp::helper_reply::Outcome::Failure(failure)),
            ..
        }) => Err(format!(
            "the helper refused ReadStallSummaries: {}",
            failure.detail
        )),
        Ok(_) => Err("the helper answered ReadStallSummaries with something else".to_string()),
        Err(e) => Err(format!("the helper's reply does not decode: {e}")),
    }
}

/// The last status, refreshed in the background at most once per
/// [`STATUS_TTL`], so a heartbeat reads a cache and never connects.
#[derive(Clone)]
pub struct Cache {
    paths: Arc<Paths>,
    last: Arc<Mutex<Option<(Instant, HelperStatus)>>>,
    refreshing: Arc<std::sync::atomic::AtomicBool>,
}

impl Cache {
    pub fn new(paths: Paths) -> Self {
        Self {
            paths: Arc::new(paths),
            last: Arc::new(Mutex::new(None)),
            refreshing: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        }
    }

    pub fn paths(&self) -> &Paths {
        &self.paths
    }

    /// Store a status just taken (a `GetHelperStatus` answers from the wire and
    /// leaves the cache fresh).
    pub fn store(&self, status: &HelperStatus) {
        *self.last.lock().unwrap_or_else(|e| e.into_inner()) =
            Some((Instant::now(), status.clone()));
    }

    /// The cached units, reduced to what a heartbeat carries (unit, state,
    /// version, the digest of the binary running). Empty until the first refresh lands: unknown, never absent.
    /// A stale cache starts one refresh and answers with what it has.
    pub fn units_for_facts(&self) -> Vec<UnitStatus> {
        let (fresh, units) = {
            let last = self.last.lock().unwrap_or_else(|e| e.into_inner());
            match last.as_ref() {
                Some((at, status)) => (at.elapsed() < STATUS_TTL, status.units.clone()),
                None => (false, Vec::new()),
            }
        };
        if !fresh {
            self.refresh_in_background();
        }
        units
            .into_iter()
            .map(|u| UnitStatus {
                unit: u.unit,
                state: u.state,
                version: u.version,
                binary_sha256: u.binary_sha256,
                update_mode: u.update_mode,
                ..Default::default()
            })
            .collect()
    }

    fn refresh_in_background(&self) {
        self.refresh_with(status);
    }

    /// One refresh at a time. The flag is reset by a drop guard, so a panic in
    /// `work` cannot leave it set and stop every later refresh.
    fn refresh_with(&self, work: impl FnOnce(&Paths) -> HelperStatus + Send + 'static) {
        use std::sync::atomic::Ordering;
        if self.refreshing.swap(true, Ordering::SeqCst) {
            return;
        }
        let cache = self.clone();
        std::thread::spawn(move || {
            let _reset = ResetOnDrop(cache.refreshing.clone());
            let status = work(&cache.paths);
            cache.store(&status);
        });
    }
}

/// Clears the refresh flag when dropped, on every path including a panic.
struct ResetOnDrop(Arc<std::sync::atomic::AtomicBool>);

impl Drop for ResetOnDrop {
    fn drop(&mut self) {
        self.0.store(false, std::sync::atomic::Ordering::SeqCst);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::os::unix::net::UnixListener;

    /// What a scratch unit does with a connection.
    #[derive(Clone)]
    enum Behaviour {
        /// Reply with this encoded frame body.
        Reply(Vec<u8>),
        /// Read the request and close without a reply.
        Close,
        /// Read the request, then never answer.
        Silence,
        /// Answer the first connection with this frame, close every later one.
        CloseAfterHello(Vec<u8>),
        /// Close the first connection, answer every later one with this frame.
        CloseFirst(Vec<u8>),
        /// Send a length prefix over the limit.
        Oversize,
    }

    fn serve(listener: UnixListener, behaviour: Behaviour, requests: Arc<Mutex<Vec<Vec<u8>>>>) {
        std::thread::spawn(move || {
            let mut seen = 0usize;
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { return };
                let mut len = [0u8; 4];
                if stream.read_exact(&mut len).is_err() {
                    continue;
                }
                let mut body = vec![0u8; u32::from_be_bytes(len) as usize];
                let _ = stream.read_exact(&mut body);
                requests.lock().unwrap().push(body);
                seen += 1;
                match &behaviour {
                    Behaviour::CloseAfterHello(reply) if seen == 1 => {
                        let _ = stream.write_all(&(reply.len() as u32).to_be_bytes());
                        let _ = stream.write_all(reply);
                    }
                    Behaviour::CloseAfterHello(_) => {}
                    Behaviour::CloseFirst(reply) if seen > 1 => {
                        let _ = stream.write_all(&(reply.len() as u32).to_be_bytes());
                        let _ = stream.write_all(reply);
                    }
                    Behaviour::CloseFirst(_) => {}
                    Behaviour::Reply(reply) => {
                        let _ = stream.write_all(&(reply.len() as u32).to_be_bytes());
                        let _ = stream.write_all(reply);
                    }
                    Behaviour::Close => {}
                    Behaviour::Silence => {
                        std::thread::sleep(Duration::from_secs(30));
                    }
                    Behaviour::Oversize => {
                        let _ = stream.write_all(&u32::MAX.to_be_bytes());
                    }
                }
            }
        });
    }

    fn hello_reply(unit: hp::Unit, protocol: u32) -> Vec<u8> {
        hp::HelperReply {
            id: 1,
            outcome: Some(hp::helper_reply::Outcome::Hello(hp::HelloReply {
                protocol_version: protocol,
                helper_version: "1.2.3".into(),
                binary_sha256: "abc".into(),
                unit: unit as i32,
                capabilities: vec!["protocol.hello".into()],
                unavailable: vec![hp::Unavailable {
                    capability: "x".into(),
                    reason: "y".into(),
                }],
                update_mode: "unsigned".into(),
            })),
        }
        .encode_to_vec()
    }

    struct Fixture {
        _dir: tempfile::TempDir,
        paths: Paths,
        requests: Arc<Mutex<Vec<Vec<u8>>>>,
    }

    fn fixture() -> Fixture {
        let dir = tempfile::tempdir().unwrap();
        let paths = Paths {
            serve: dir.path().join("helper.sock"),
            actions: dir.path().join("actions.sock"),
            caches: dir.path().join("caches.sock"),
            binary: dir.path().join("spark-pulse-helper"),
        };
        Fixture {
            _dir: dir,
            paths,
            requests: Arc::new(Mutex::new(Vec::new())),
        }
    }

    impl Fixture {
        fn listen(&self, unit: hp::Unit, behaviour: Behaviour) {
            let socket = self.paths.socket(unit).unwrap();
            let listener = UnixListener::bind(socket).unwrap();
            serve(listener, behaviour, self.requests.clone());
        }
    }

    /// Bind and drop: the file stays, the listener is gone. A listener's
    /// descriptor can be copied into another test's forked child for a moment
    /// (a macOS socket is made close-on-exec in a second step), and until that
    /// child execs the socket still answers a connect and hangs up. This
    /// returns when nothing listens, as the tests using it say.
    fn stale_socket(path: &std::path::Path) {
        drop(UnixListener::bind(path).unwrap());
        let give_up = std::time::Instant::now() + std::time::Duration::from_secs(30);
        while !matches!(
            std::os::unix::net::UnixStream::connect(path),
            Err(e) if e.kind() == std::io::ErrorKind::ConnectionRefused
        ) {
            assert!(std::time::Instant::now() < give_up, "a listener stayed");
            std::thread::sleep(std::time::Duration::from_millis(2));
        }
    }

    fn state_of(status: &UnitStatus) -> State {
        State::try_from(status.state).unwrap()
    }

    /// A request that changes something, so `invoke` asks a Hello first.
    fn action_bytes() -> Vec<u8> {
        hp::HelperRequest {
            id: 3,
            action: Some(hp::helper_request::Action::EnableLinger(
                hp::EnableLinger::default(),
            )),
        }
        .encode_to_vec()
    }

    fn invoke_of(unit: hp::Unit, request: Vec<u8>) -> InvokeHelper {
        InvokeHelper {
            unit: unit as i32,
            request,
        }
    }

    #[test]
    fn a_unit_that_answers_a_hello_is_running_with_its_details() {
        let f = fixture();
        f.listen(
            hp::Unit::Serve,
            Behaviour::Reply(hello_reply(hp::Unit::Serve, PROTOCOL_VERSION)),
        );
        let status = probe(&f.paths, hp::Unit::Serve);
        assert_eq!(state_of(&status), State::Running);
        assert_eq!(status.version, "1.2.3");
        assert_eq!(status.binary_sha256, "abc");
        assert_eq!(status.capabilities, vec!["protocol.hello"]);
        assert_eq!(status.unavailable.len(), 1);
        assert_eq!(status.update_mode, "unsigned");
    }

    #[test]
    fn no_socket_and_no_binary_is_absent_and_with_a_binary_stopped() {
        let f = fixture();
        let absent = probe(&f.paths, hp::Unit::Actions);
        assert_eq!(state_of(&absent), State::Absent);
        std::fs::write(&f.paths.binary, b"#!/bin/sh\n").unwrap();
        let stopped = probe(&f.paths, hp::Unit::Actions);
        assert_eq!(state_of(&stopped), State::Stopped);
        assert!(stopped.detail.contains("installed"), "{}", stopped.detail);
    }

    #[test]
    fn a_socket_file_nobody_listens_on_is_stopped() {
        let f = fixture();
        stale_socket(&f.paths.serve);
        assert_eq!(state_of(&probe(&f.paths, hp::Unit::Serve)), State::Stopped);
    }

    #[test]
    fn a_protocol_mismatch_or_a_wrong_unit_is_incompatible() {
        let f = fixture();
        f.listen(
            hp::Unit::Serve,
            Behaviour::Reply(hello_reply(hp::Unit::Serve, PROTOCOL_VERSION + 1)),
        );
        let old = probe(&f.paths, hp::Unit::Serve);
        assert_eq!(state_of(&old), State::Incompatible);
        assert_eq!(old.protocol_version, PROTOCOL_VERSION + 1);
        f.listen(
            hp::Unit::Actions,
            Behaviour::Reply(hello_reply(hp::Unit::Serve, PROTOCOL_VERSION)),
        );
        assert_eq!(
            state_of(&probe(&f.paths, hp::Unit::Actions)),
            State::Incompatible
        );
    }

    #[test]
    fn only_a_failed_connect_is_proof_the_request_never_reached_the_helper() {
        // Nobody listens: the real error `invoke` builds for it.
        let f = fixture();
        let error = invoke(&f.paths, &invoke_of(hp::Unit::Actions, hello_bytes())).unwrap_err();
        assert_eq!(error.kind, NOT_DELIVERED);
        assert!(never_reached(&error), "{error:?}");
        // A socket nobody accepts on (bound, then dropped) is a failed connect too.
        stale_socket(&f.paths.serve);
        let stale = invoke(&f.paths, &invoke_of(hp::Unit::Serve, hello_bytes())).unwrap_err();
        assert!(never_reached(&stale), "{stale:?}");
        // The unit took the connection and hung up while it stayed alive: it
        // may have been mid-request, so the outcome is unknown, not "not acted on".
        f.listen(
            hp::Unit::Actions,
            Behaviour::CloseAfterHello(hello_reply(hp::Unit::Actions, PROTOCOL_VERSION)),
        );
        let closed = invoke(&f.paths, &invoke_of(hp::Unit::Actions, action_bytes())).unwrap_err();
        assert_eq!(closed.kind, TIMEOUT);
        // The Hello was answered, the request itself was written and the unit
        // hung up: a refusal cannot be told from a crash, so it is unknown.
        assert_eq!(f.requests.lock().unwrap().len(), 2);
        assert!(!is_unavailable(&closed.kind), "{closed:?}");
        assert!(!never_reached(&closed), "{closed:?}");
        // The kinds that say the outcome is unknown are never proof.
        for kind in [TIMEOUT, PROTOCOL, UNAVAILABLE, "ValueError"] {
            assert!(!never_reached(&OpError::new(kind, "x")));
        }
    }

    #[test]
    fn a_helper_that_hangs_up_has_refused_us() {
        let f = fixture();
        f.listen(hp::Unit::Serve, Behaviour::Close);
        assert_eq!(state_of(&probe(&f.paths, hp::Unit::Serve)), State::Refused);
        let before = f.requests.lock().unwrap().len();
        let error = invoke(&f.paths, &invoke_of(hp::Unit::Serve, action_bytes())).unwrap_err();
        assert_eq!(error.kind, UNAVAILABLE);
        assert!(error.message.starts_with("REFUSED: "), "{}", error.message);
        // The request itself was never sent: only the Hello arrived.
        // Asked twice, then told apart from a unit that is merely busy.
        assert_eq!(f.requests.lock().unwrap().len(), before + 2);
        assert!(
            error.message.contains("connection limit"),
            "{}",
            error.message
        );
    }

    #[test]
    fn a_hang_up_at_the_connection_limit_is_not_read_as_a_wrong_user() {
        let f = fixture();
        // The first connection is closed (a unit at its cap), the second is
        // answered: the Hello is retried once, and the request goes through.
        let pong = hp::HelperReply {
            id: 3,
            outcome: Some(hp::helper_reply::Outcome::Pong(hp::Pong {})),
        }
        .encode_to_vec();
        f.listen(hp::Unit::Actions, Behaviour::CloseFirst(pong.clone()));
        let answer = invoke(&f.paths, &invoke_of(hp::Unit::Actions, action_bytes())).unwrap();
        assert_eq!(answer.reply, pong);
    }

    #[test]
    fn a_socket_the_user_may_not_open_is_refused() {
        use std::os::unix::fs::PermissionsExt;
        if unsafe { libc::geteuid() } == 0 {
            return; // root opens everything
        }
        let f = fixture();
        let listener = UnixListener::bind(&f.paths.serve).unwrap();
        std::fs::set_permissions(&f.paths.serve, std::fs::Permissions::from_mode(0o000)).unwrap();
        assert_eq!(state_of(&probe(&f.paths, hp::Unit::Serve)), State::Refused);
        drop(listener);
    }

    #[test]
    fn each_unit_is_reported_on_its_own() {
        let f = fixture();
        f.listen(
            hp::Unit::Actions,
            Behaviour::Reply(hello_reply(hp::Unit::Actions, PROTOCOL_VERSION)),
        );
        // Only `actions` answers: every other unit this platform runs is
        // absent, and nothing merges the states. A Mac runs `actions` alone.
        let all = status(&f.paths);
        let expected: Vec<i32> = spark_pulse_helper::units::on_host()
            .iter()
            .map(|d| d.unit as i32)
            .collect();
        assert_eq!(
            all.units.iter().map(|u| u.unit).collect::<Vec<_>>(),
            expected
        );
        for unit in &all.units {
            let want = if unit.unit == hp::Unit::Actions as i32 {
                State::Running
            } else {
                State::Absent
            };
            assert_eq!(state_of(unit), want, "{}", unit.unit);
        }
    }

    #[test]
    fn invoke_relays_the_bytes_and_returns_the_reply_untouched() {
        let f = fixture();
        let reply = hp::HelperReply {
            id: 9,
            outcome: Some(hp::helper_reply::Outcome::Pong(hp::Pong {})),
        }
        .encode_to_vec();
        f.listen(hp::Unit::Actions, Behaviour::Reply(reply.clone()));
        let request = hp::HelperRequest {
            id: 9,
            action: Some(hp::helper_request::Action::Ping(hp::Ping {})),
        }
        .encode_to_vec();
        let answer = invoke(&f.paths, &invoke_of(hp::Unit::Actions, request.clone())).unwrap();
        assert_eq!(answer.reply, reply);
        assert_eq!(f.requests.lock().unwrap().as_slice(), &[request]);
    }

    #[test]
    fn a_request_goes_to_the_unit_it_names_and_only_that_one() {
        let f = fixture();
        let pong = hp::HelperReply {
            id: 1,
            outcome: Some(hp::helper_reply::Outcome::Pong(hp::Pong {})),
        }
        .encode_to_vec();
        f.listen(hp::Unit::Serve, Behaviour::Reply(pong));
        // The actions socket does not exist: naming it must not fall back to serve.
        let error = invoke(&f.paths, &invoke_of(hp::Unit::Actions, hello_bytes())).unwrap_err();
        assert_eq!(error.kind, NOT_DELIVERED);
        assert!(error.message.starts_with("ABSENT: "), "{}", error.message);
        assert!(f.requests.lock().unwrap().is_empty());
    }

    #[test]
    fn an_unspecified_unit_or_an_oversize_request_is_refused_before_any_connect() {
        let f = fixture();
        let none = invoke(
            &f.paths,
            &InvokeHelper {
                unit: 0,
                request: vec![],
            },
        )
        .unwrap_err();
        assert_eq!(none.kind, "ValueError");
        let big = invoke_of(hp::Unit::Serve, vec![0; server::MAX_FRAME + 1]);
        assert_eq!(invoke(&f.paths, &big).unwrap_err().kind, "ValueError");
    }

    #[test]
    fn an_oversize_reply_is_a_protocol_error_not_an_allocation() {
        let f = fixture();
        f.listen(hp::Unit::Serve, Behaviour::Oversize);
        let error = invoke(&f.paths, &invoke_of(hp::Unit::Serve, hello_bytes())).unwrap_err();
        assert_eq!(error.kind, PROTOCOL);
        assert!(
            error.message.starts_with("INCOMPATIBLE: "),
            "{}",
            error.message
        );
    }

    #[test]
    fn a_silent_helper_times_out_and_a_timeout_is_not_a_refusal() {
        // The real wait is the registry's longest timeout plus a margin;
        // exercise the same mapping through the lower layer with a short read.
        let f = fixture();
        f.listen(hp::Unit::Serve, Behaviour::Silence);
        let socket = f.paths.socket(hp::Unit::Serve).unwrap();
        match relay(socket, &hello_bytes(), Duration::from_millis(200)) {
            Relay::Read(e) => assert!(is_timeout(&e), "{e:?}"),
            _ => panic!("a silent unit is a read-phase timeout"),
        }
    }

    #[test]
    fn the_read_wait_comes_from_the_registry() {
        assert!(client::read_timeout() > Duration::from_secs(5));
    }

    #[test]
    fn the_facts_cache_starts_empty_then_carries_unit_state_and_version_only() {
        let f = fixture();
        f.listen(
            hp::Unit::Actions,
            Behaviour::Reply(hello_reply(hp::Unit::Actions, PROTOCOL_VERSION)),
        );
        let cache = Cache::new(f.paths.clone());
        assert!(
            cache.units_for_facts().is_empty(),
            "unknown before the first refresh"
        );
        let mut units = Vec::new();
        for _ in 0..100 {
            units = cache.units_for_facts();
            if !units.is_empty() {
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        assert_eq!(units.len(), spark_pulse_helper::units::on_host().len());
        let actions = units
            .iter()
            .find(|u| u.unit == hp::Unit::Actions as i32)
            .unwrap();
        assert_eq!(state_of(actions), State::Running);
        assert_eq!(actions.version, "1.2.3");
        assert!(actions.capabilities.is_empty());
    }

    #[test]
    fn a_hello_that_is_never_answered_is_unknown_not_stopped() {
        let f = fixture();
        f.listen(hp::Unit::Serve, Behaviour::Silence);
        // Exercise the mapping with a short read through the same path.
        let socket = f.paths.socket(hp::Unit::Serve).unwrap();
        let Relay::Read(e) = relay(socket, &hello_bytes(), Duration::from_millis(100)) else {
            panic!("expected a read-phase failure")
        };
        assert!(is_timeout(&e));
        // The real probe uses HELLO_TIMEOUT (5s); keep the test fast by
        // checking the classification the probe applies to that case.
        assert_ne!(classify(&e, socket, &f.paths.binary).state, State::Unknown);
        // ... and that the probe itself maps it to UNKNOWN.
        let status = probe(&f.paths, hp::Unit::Serve);
        assert_eq!(state_of(&status), State::Unknown);
        assert!(status
            .detail
            .contains("accepted the connection and did not answer"));
    }

    #[test]
    fn a_panicking_refresh_does_not_wedge_the_cache() {
        let f = fixture();
        let cache = Cache::new(f.paths.clone());
        cache.refresh_with(|_| panic!("the status read blew up"));
        for _ in 0..100 {
            if !cache.refreshing.load(std::sync::atomic::Ordering::SeqCst) {
                break;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(!cache.refreshing.load(std::sync::atomic::Ordering::SeqCst));
        // A later refresh runs.
        cache.refresh_with(|_| HelperStatus {
            units: vec![UnitStatus::default()],
        });
        for _ in 0..100 {
            if cache.last.lock().unwrap().is_some() {
                break;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(cache.last.lock().unwrap().is_some());
    }

    #[test]
    fn a_connect_that_fails_is_unavailable_and_nothing_was_sent() {
        let f = fixture();
        let error = invoke(&f.paths, &invoke_of(hp::Unit::Serve, hello_bytes())).unwrap_err();
        assert_eq!(error.kind, NOT_DELIVERED);
    }

    fn stalls_reply(unavailable: &str) -> Vec<u8> {
        hp::HelperReply {
            id: 1,
            outcome: Some(hp::helper_reply::Outcome::Stalls(hp::StallSummaries {
                summaries: if unavailable.is_empty() {
                    vec![hp::StallSummary {
                        container_id: "abc123abc123".into(),
                        kind: "reclaim".into(),
                        count: 2,
                        total_ns: 5_000_000,
                        buckets: vec![0, 2],
                    }]
                } else {
                    vec![]
                },
                window_seconds: 60,
                unavailable: unavailable.into(),
                ..Default::default()
            })),
        }
        .encode_to_vec()
    }

    #[test]
    fn stall_summaries_are_read_from_the_serve_unit_with_the_threshold() {
        let f = fixture();
        f.listen(hp::Unit::Serve, Behaviour::Reply(stalls_reply("")));
        let got = read_stalls(&f.paths, 250).unwrap();
        assert_eq!(got.summaries.len(), 1);
        assert_eq!(got.summaries[0].container_id, "abc123abc123");
        let sent = f.requests.lock().unwrap().clone();
        let request = hp::HelperRequest::decode(sent[0].as_slice()).unwrap();
        assert!(matches!(
            request.action,
            Some(hp::helper_request::Action::ReadStallSummaries(r)) if r.stall_event_ms == 250
        ));
    }

    #[test]
    fn a_probe_that_is_not_attached_is_its_reason_and_an_absent_helper_is_its_own() {
        let f = fixture();
        f.listen(
            hp::Unit::Serve,
            Behaviour::Reply(stalls_reply("this kernel has no BTF")),
        );
        assert_eq!(
            read_stalls(&f.paths, 0).unwrap_err(),
            "this kernel has no BTF"
        );
        // No helper at all: the transport says so.
        let none = fixture();
        let reason = read_stalls(&none.paths, 0).unwrap_err();
        assert!(reason.contains("ABSENT"), "{reason}");
    }
}
