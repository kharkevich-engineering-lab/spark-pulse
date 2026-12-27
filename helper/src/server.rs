//! The unix-socket server both units run.
//!
//! One request, one reply per connection. The framing is a 4-byte big-endian
//! length and then one prost message, 1 MiB at most. The caller is checked
//! with `SO_PEERCRED` before a byte is read: any uid but the agent's is closed
//! without a reply.

use crate::catalogue::{self, Env, Registered};
use crate::proto::{
    helper_reply::Outcome, helper_request, Failure, FailureKind, HelloReply, HelperReply,
    HelperRequest, Pong, StallSummaries, Unavailable, Unit,
};
use prost::Message;
use std::io::{Read, Write};
use std::os::unix::fs::{FileTypeExt, PermissionsExt};
use std::os::unix::io::AsRawFd;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{mpsc, Arc, OnceLock};
use std::time::{Duration, Instant};

/// A frame larger than this is refused unread.
pub const MAX_FRAME: usize = 1 << 20;
const IO_TIMEOUT: Duration = Duration::from_secs(5);
const MAX_CONNECTIONS: usize = 32;
/// Actions running at once. `Hello`, `Ping`, `PollEvents` and `ReadStallSummaries`
/// never take a slot, so a slow action cannot block them.
const MAX_ACTIONS: usize = 4;

/// The directory override; the units use their own default and never set it.
pub const RUNTIME_DIR_ENV: &str = "SPARK_PULSE_HELPER_RUNTIME_DIR";

/// Each unit has its own runtime directory: systemd removes a unit's runtime
/// directory when it stops, so a shared one would delete the other's socket.
pub fn default_runtime_dir(unit: Unit) -> PathBuf {
    crate::units::runtime_dir(unit)
}

pub fn socket_name(unit: Unit) -> &'static str {
    crate::units::def(unit).socket
}

/// The caller check, on its own so it is testable without a second uid.
pub fn peer_allowed(peer_uid: u32, agent_uid: u32) -> bool {
    peer_uid == agent_uid
}

#[cfg(target_os = "linux")]
fn peer_uid(stream: &UnixStream) -> std::io::Result<u32> {
    let mut cred = libc::ucred {
        pid: 0,
        uid: 0,
        gid: 0,
    };
    let mut len = std::mem::size_of::<libc::ucred>() as libc::socklen_t;
    let rc = unsafe {
        libc::getsockopt(
            stream.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            &mut cred as *mut _ as *mut libc::c_void,
            &mut len,
        )
    };
    if rc != 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(cred.uid)
}

/// The peer on a Mac.
#[cfg(not(target_os = "linux"))]
fn peer_uid(stream: &UnixStream) -> std::io::Result<u32> {
    let (mut uid, mut gid) = (0, 0);
    if unsafe { libc::getpeereid(stream.as_raw_fd(), &mut uid, &mut gid) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(uid)
}

/// The primary group of `uid`, which owns the sockets.
pub fn primary_gid(uid: u32) -> std::io::Result<u32> {
    let mut buf = vec![0u8; 4096];
    let mut pwd: libc::passwd = unsafe { std::mem::zeroed() };
    let mut result: *mut libc::passwd = std::ptr::null_mut();
    let rc = unsafe {
        libc::getpwuid_r(
            uid,
            &mut pwd,
            buf.as_mut_ptr() as *mut libc::c_char,
            buf.len(),
            &mut result,
        )
    };
    if rc != 0 || result.is_null() {
        return Err(std::io::Error::other(format!(
            "no passwd entry for uid {uid}"
        )));
    }
    Ok(pwd.pw_gid)
}

/// Name of the file a unit leaves in its runtime directory: the digest of the
/// binary it is running, for the update action to compare (that unit cannot
/// read another process's `/proc/<pid>/exe`, and a socket answers only the
/// agent's uid).
pub fn digest_file(unit: Unit) -> &'static str {
    crate::units::def(unit).digest_file
}

/// Write `unit`'s own digest into `dir`. Best effort: a failure is logged and
/// reads, to the update action, as an unreadable unit (restart needed).
pub fn publish_digest(unit: Unit, dir: &Path) {
    let file = digest_file(unit);
    let tmp = dir.join(format!(".{file}.new"));
    let written = std::fs::write(&tmp, format!("{}\n", executable_sha256()))
        .and_then(|_| std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o644)))
        .and_then(|_| std::fs::rename(&tmp, dir.join(file)));
    if let Err(e) = written {
        eprintln!(
            "spark-pulse-helper: cannot publish the {} digest: {e}",
            unit.as_str_name()
        );
    }
}

/// The digest of the binary this process runs. Linux keeps that file readable
/// after it is replaced; a Mac has only its path, so there `serve` asks for
/// this first thing, which leaves an update only the moment of the start to
/// put another file there. Empty, and logged, when it cannot be read.
pub(crate) fn executable_sha256() -> &'static str {
    static DIGEST: OnceLock<String> = OnceLock::new();
    DIGEST.get_or_init(|| {
        use sha2::{Digest, Sha256};
        #[cfg(target_os = "macos")]
        let bytes = std::env::current_exe().and_then(std::fs::read);
        #[cfg(not(target_os = "macos"))]
        let bytes = std::fs::read("/proc/self/exe");
        bytes
            .inspect_err(|e| eprintln!("spark-pulse-helper: cannot read its own binary: {e}"))
            .map(|bytes| {
                Sha256::digest(bytes)
                    .iter()
                    .map(|b| format!("{b:02x}"))
                    .collect()
            })
            .unwrap_or_default()
    })
}

fn pool() -> &'static prost_reflect::DescriptorPool {
    static POOL: OnceLock<prost_reflect::DescriptorPool> = OnceLock::new();
    POOL.get_or_init(|| {
        prost_reflect::DescriptorPool::decode(crate::proto::DESCRIPTOR_SET)
            .expect("the embedded descriptor set decodes")
    })
}

/// Does the message, or anything inside it, carry a field the proto does not
/// name? The typed decode drops those silently; the action set is closed, so
/// here they are refused.
fn has_unknown(message: &prost_reflect::DynamicMessage) -> bool {
    use prost_reflect::Value;
    fn value(v: &Value) -> bool {
        match v {
            Value::Message(m) => has_unknown(m),
            Value::List(items) => items.iter().any(value),
            Value::Map(map) => map.values().any(value),
            _ => false,
        }
    }
    message.unknown_fields().next().is_some() || message.fields().any(|(_, v)| value(v))
}

/// Why a request did not decode: the id it carried (0 when it could not be
/// read), the kind of answer and the words.
#[derive(Debug)]
pub struct Undecodable {
    pub id: u64,
    pub kind: FailureKind,
    pub detail: String,
}

impl Undecodable {
    /// The refusal, carrying the request's own id.
    pub fn reply(self) -> HelperReply {
        reply_failure(self.id, self.kind, self.detail)
    }
}

/// Decode one request, refusing unknown fields and unknown oneof members.
///
/// A request this build does not fully understand (a newer control plane's
/// field, or oneof member) is `UNSUPPORTED` and answered with its own id, so a
/// caller reads it as "this helper is too old for that" and may go another
/// way. Only bytes that are not a request at all are `INVALID_ARGUMENT`.
pub fn decode_request(bytes: &[u8]) -> Result<HelperRequest, Undecodable> {
    let descriptor = pool()
        .get_message_by_name("sparkpulse.helper.v1.HelperRequest")
        .expect("HelperRequest is in the descriptor set");
    let malformed = |e: &dyn std::fmt::Display| Undecodable {
        id: 0,
        kind: FailureKind::InvalidArgument,
        detail: format!("malformed request: {e}"),
    };
    let dynamic =
        prost_reflect::DynamicMessage::decode(descriptor, bytes).map_err(|e| malformed(&e))?;
    if has_unknown(&dynamic) {
        let id = dynamic
            .get_field_by_name("id")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        return Err(Undecodable {
            id,
            kind: FailureKind::Unsupported,
            detail: "request carries a field or an action this helper's protocol does not define: \
                     the helper is older than the caller expects"
                .to_string(),
        });
    }
    HelperRequest::decode(bytes).map_err(|e| malformed(&e))
}

pub fn reply_failure(id: u64, kind: FailureKind, detail: impl Into<String>) -> HelperReply {
    HelperReply {
        id,
        outcome: Some(Outcome::Failure(Failure::new(kind, detail))),
    }
}

/// Exit once the reply is out and no other action holds a slot: the units are
/// socket-activated, so the next connection starts a fresh process in a fresh
/// mount namespace. Waits for in-flight actions (up to the longest action
/// timeout, so a stuck one cannot keep a stale process forever) rather than
/// cutting them off.
fn exit_when_idle(actions: Arc<AtomicUsize>, draining: Arc<std::sync::atomic::AtomicBool>) {
    begin_drain(&draining, idle_cap() + DRAIN_SLACK);
    crate::vital(move || {
        std::thread::sleep(Duration::from_millis(500));
        wait_idle(&actions, 0, idle_cap());
        std::process::exit(0);
    });
}

/// What a drain is given beyond the wait for the actions in flight to end its
/// own restart in.
pub(crate) const DRAIN_SLACK: Duration = Duration::from_secs(60);

/// Stop admitting new actions, for at most `limit`. Both ways out of a restart
/// end the process (a clean exit after the wait, an abort on a panic), so the
/// flag normally dies with it; the limit is for the one that does not, a restart
/// that was abandoned and left alive: the helper then takes actions again
/// instead of refusing everything for good.
pub(crate) fn begin_drain(draining: &Arc<std::sync::atomic::AtomicBool>, limit: Duration) {
    draining.store(true, Ordering::SeqCst);
    let flag = draining.clone();
    std::thread::spawn(move || {
        std::thread::sleep(limit);
        if flag.swap(false, Ordering::SeqCst) {
            eprintln!(
                "spark-pulse-helper: the restart did not happen within {}s; taking actions again",
                limit.as_secs()
            );
        }
    });
}

/// How long a restart waits for the actions in flight: the longest an action
/// may run (its caller has been told to expect nothing later) and a margin.
pub(crate) fn idle_cap() -> Duration {
    crate::catalogue::longest_timeout() + Duration::from_secs(10)
}

/// Wait until at most `others` actions are running, or `cap` has passed.
/// `true` when the helper went idle; `false` when the cap ended the wait.
pub(crate) fn wait_idle(actions: &AtomicUsize, others: usize, cap: Duration) -> bool {
    let deadline = std::time::Instant::now() + cap;
    loop {
        if actions.load(Ordering::SeqCst) <= others {
            return true;
        }
        if std::time::Instant::now() >= deadline {
            return false;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
}

/// A counter that gives back its slot when dropped.
struct Slot(Arc<AtomicUsize>);

impl Slot {
    fn take(counter: &Arc<AtomicUsize>, max: usize) -> Option<Slot> {
        let mut current = counter.load(Ordering::SeqCst);
        loop {
            if current >= max {
                return None;
            }
            match counter.compare_exchange(current, current + 1, Ordering::SeqCst, Ordering::SeqCst)
            {
                Ok(_) => return Some(Slot(counter.clone())),
                Err(seen) => current = seen,
            }
        }
    }
}

impl Drop for Slot {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::SeqCst);
    }
}

pub struct Server {
    listener: UnixListener,
    socket_path: Option<PathBuf>,
    unit: Unit,
    agent_uid: u32,
    env: Env,
    probes: Arc<crate::ebpf::ProbeSet>,
}

impl Server {
    /// Serve the socket systemd opened for this unit (`LISTEN_FDS`). This is
    /// how both units run: the `.socket` unit owns the path, mode 0660, owner
    /// root and the agent's group (`SocketMode=`/`SocketUser=`/`SocketGroup=`),
    /// so the helper needs no `CAP_CHOWN` to give the agent access.
    pub fn from_activation(unit: Unit, agent_uid: u32, env: Env) -> std::io::Result<Server> {
        use std::os::unix::io::FromRawFd;
        let pid_matches = std::env::var("LISTEN_PID")
            .ok()
            .and_then(|p| p.parse::<u32>().ok())
            == Some(std::process::id());
        let fds: i32 = std::env::var("LISTEN_FDS")
            .ok()
            .and_then(|n| n.parse().ok())
            .unwrap_or(0);
        if !pid_matches || fds != 1 {
            return Err(std::io::Error::other(
                "not socket-activated: expected LISTEN_PID to be this process and LISTEN_FDS=1",
            ));
        }
        // Not inherited by anything this process starts.
        std::env::remove_var("LISTEN_PID");
        std::env::remove_var("LISTEN_FDS");
        std::env::remove_var("LISTEN_FDNAMES");
        const SD_LISTEN_FDS_START: i32 = 3;
        // SAFETY: systemd passed this descriptor to this process alone.
        let listener = unsafe { UnixListener::from_raw_fd(SD_LISTEN_FDS_START) };
        let mut accepting: libc::c_int = 0;
        let mut len = std::mem::size_of::<libc::c_int>() as libc::socklen_t;
        let rc = unsafe {
            libc::getsockopt(
                SD_LISTEN_FDS_START,
                libc::SOL_SOCKET,
                libc::SO_ACCEPTCONN,
                &mut accepting as *mut _ as *mut libc::c_void,
                &mut len,
            )
        };
        if rc != 0 || accepting == 0 {
            return Err(std::io::Error::other(
                "descriptor 3 is not a listening unix socket",
            ));
        }
        Ok(Self::from_listener(unit, listener, None, agent_uid, env))
    }

    /// Serve the socket launchd opened for this job: `Listener` under the
    /// plist's `Sockets`, whose path, mode and owner launchd keeps, as systemd
    /// does on Linux (#532). `None` when launchd did not start this process.
    #[cfg(target_os = "macos")]
    pub fn from_launchd(unit: Unit, agent_uid: u32, env: Env) -> Option<std::io::Result<Server>> {
        use std::os::unix::io::FromRawFd;
        extern "C" {
            fn launch_activate_socket(
                name: *const libc::c_char,
                fds: *mut *mut libc::c_int,
                count: *mut libc::size_t,
            ) -> libc::c_int;
        }
        let (mut fds, mut count) = (std::ptr::null_mut(), 0);
        // SAFETY: the name is a C string and both out-pointers are ours.
        let rc = unsafe { launch_activate_socket(c"Listener".as_ptr(), &mut fds, &mut count) };
        if rc == libc::ESRCH {
            return None;
        }
        if rc != 0 {
            // Never a bind of our own: launchd started this, so its plist is
            // what is wrong.
            return Some(Err(std::io::Error::other(format!(
                "launchd did not hand over the socket `Listener` of this job's plist: {}",
                std::io::Error::from_raw_os_error(rc)
            ))));
        }
        // SAFETY: on success `fds` is a malloc'd array of `count` descriptors
        // that are this process's own.
        let owned: Vec<libc::c_int> = unsafe {
            let owned = std::slice::from_raw_parts(fds, count).to_vec();
            libc::free(fds.cast());
            owned
        };
        let [fd] = owned[..] else {
            return Some(Err(std::io::Error::other(format!(
                "launchd passed {count} sockets, not one"
            ))));
        };
        // SAFETY: as above. Not inherited by anything this process starts.
        let listener = unsafe {
            libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC);
            UnixListener::from_raw_fd(fd)
        };
        Some(Ok(Self::from_listener(
            unit, listener, None, agent_uid, env,
        )))
    }

    fn from_listener(
        unit: Unit,
        listener: UnixListener,
        socket_path: Option<PathBuf>,
        agent_uid: u32,
        env: Env,
    ) -> Server {
        Server {
            listener,
            socket_path,
            unit,
            agent_uid,
            env,
            probes: crate::ebpf::ProbeSet::empty(),
        }
    }

    /// Serve events from `probes` (the `serve` unit's eBPF set, #255) and
    /// report what each could not do in `Hello`.
    pub fn with_probes(mut self, probes: Arc<crate::ebpf::ProbeSet>) -> Server {
        self.probes = probes;
        self
    }

    /// Bind the unit's socket in `dir` itself, for tests and development:
    /// mode 0660, group the agent user's primary group. Changing the group
    /// needs root's ownership or `CAP_CHOWN`, which the units do not hold, so
    /// outside socket activation this *refuses* (and removes the socket)
    /// rather than serve with a group the agent is not in.
    pub fn bind(unit: Unit, dir: &Path, agent_uid: u32, env: Env) -> std::io::Result<Server> {
        let gid = primary_gid(agent_uid)?;
        Self::bind_with_group(unit, dir, agent_uid, gid, env)
    }

    /// As [`Server::bind`] with the socket's group given. The tests use it to
    /// name a caller uid other than their own without needing to be root.
    pub fn bind_with_group(
        unit: Unit,
        dir: &Path,
        agent_uid: u32,
        gid: u32,
        env: Env,
    ) -> std::io::Result<Server> {
        std::fs::create_dir_all(dir)?;
        let socket_path = dir.join(socket_name(unit));
        if let Ok(meta) = std::fs::symlink_metadata(&socket_path) {
            // Only a stale socket is removed; anything else is somebody's file.
            if meta.file_type().is_socket() {
                std::fs::remove_file(&socket_path)?;
            } else {
                return Err(std::io::Error::other(format!(
                    "{} exists and is not a socket",
                    socket_path.display()
                )));
            }
        }
        // The mode and group are set right after the bind, and the peer check
        // refuses every uid but the agent's whatever the mode says. (No umask
        // juggling here: it is process-global.)
        let listener = UnixListener::bind(&socket_path)?;
        let c_path = std::ffi::CString::new(socket_path.as_os_str().as_encoded_bytes())
            .map_err(std::io::Error::other)?;
        // uid -1 leaves the owner as it is; the group is the agent user's.
        let finished = if unsafe { libc::chown(c_path.as_ptr(), u32::MAX, gid) } != 0 {
            Err(std::io::Error::last_os_error())
        } else {
            std::fs::set_permissions(&socket_path, std::fs::Permissions::from_mode(0o660))
        };
        if let Err(e) = finished {
            let _ = std::fs::remove_file(&socket_path);
            return Err(e);
        }
        Ok(Self::from_listener(
            unit,
            listener,
            Some(socket_path),
            agent_uid,
            env,
        ))
    }

    /// The path this server bound itself; `None` under socket activation,
    /// where systemd owns it.
    pub fn socket_path(&self) -> Option<&Path> {
        self.socket_path.as_deref()
    }

    /// Accept forever; one thread per connection, bounded.
    pub fn run(self) {
        let connections = Arc::new(AtomicUsize::new(0));
        let actions = self.env.in_flight.clone();
        let shared = Arc::new(self);
        loop {
            let stream = match shared.listener.accept() {
                Ok((stream, _)) => stream,
                Err(e) => {
                    eprintln!("spark-pulse-helper: accept failed: {e}");
                    std::thread::sleep(Duration::from_millis(100));
                    continue;
                }
            };
            let Some(slot) = Slot::take(&connections, MAX_CONNECTIONS) else {
                continue; // dropped: closed with no reply
            };
            let server = shared.clone();
            let actions = actions.clone();
            std::thread::spawn(move || {
                let _slot = slot;
                server.handle(stream, &actions);
            });
        }
    }

    fn handle(&self, mut stream: UnixStream, actions: &Arc<AtomicUsize>) {
        // The caller is checked before anything is read.
        match peer_uid(&stream) {
            Ok(uid) if peer_allowed(uid, self.agent_uid) => {
                self.exchange(&mut stream, uid, actions);
            }
            _ => {}
        }
    }

    fn exchange(&self, stream: &mut UnixStream, peer: u32, actions: &Arc<AtomicUsize>) {
        let _ = stream.set_read_timeout(Some(IO_TIMEOUT));
        let _ = stream.set_write_timeout(Some(IO_TIMEOUT));
        let mut len = [0u8; 4];
        if stream.read_exact(&mut len).is_err() {
            return;
        }
        let len = u32::from_be_bytes(len) as usize;
        if len > MAX_FRAME {
            let _ = write_frame(
                stream,
                &reply_failure(0, FailureKind::InvalidArgument, "frame too large"),
            );
            return;
        }
        let mut body = vec![0u8; len];
        if stream.read_exact(&mut body).is_err() {
            return;
        }
        let reply = match decode_request(&body) {
            Err(undecodable) => undecodable.reply(),
            Ok(request) => self.dispatch(request, peer, actions),
        };
        let _ = write_frame(stream, &reply);
    }

    /// Answer one decoded request.
    pub fn dispatch(
        &self,
        request: HelperRequest,
        peer: u32,
        actions: &Arc<AtomicUsize>,
    ) -> HelperReply {
        let id = request.id;
        let Some(action) = request.action else {
            return reply_failure(id, FailureKind::InvalidArgument, "no action in the request");
        };
        let name = catalogue::action_name(&action);
        let Some(spec) = catalogue::spec_named(name) else {
            return reply_failure(id, FailureKind::Unsupported, "unknown action");
        };
        if !catalogue::hosts(self.unit, spec) {
            return reply_failure(
                id,
                FailureKind::Unsupported,
                format!("{name} is not hosted by this unit"),
            );
        }
        if !catalogue::on_platform(self.env.platform, spec) {
            return reply_failure(
                id,
                FailureKind::Unsupported,
                format!("{name} is not an action of this platform"),
            );
        }
        let outcome = match &action {
            helper_request::Action::Hello(_) => Outcome::Hello(self.hello()),
            helper_request::Action::Ping(_) => Outcome::Pong(Pong {}),
            helper_request::Action::PollEvents(poll) => {
                Outcome::Events(self.probes.poll(poll.after_cursor, poll.max))
            }
            helper_request::Action::ReadStallSummaries(read) => {
                Outcome::Stalls(self.stall_summaries(read.stall_event_ms))
            }
            other => return self.run_action(id, name, other, peer, actions),
        };
        HelperReply {
            id,
            outcome: Some(outcome),
        }
    }

    /// The reclaim and compaction stalls of the last minute (#256): the probe's
    /// aggregates when it is attached, and otherwise no summaries and the reason
    /// -- never an empty list that would read as a quiet node.
    fn stall_summaries(&self, stall_event_ms: u32) -> StallSummaries {
        match self.probes.stall_summaries(stall_event_ms) {
            Ok(summaries) => {
                let (compaction, degraded) = self.probes.stall_notes();
                StallSummaries {
                    summaries: summaries.iter().map(|s| s.to_proto()).collect(),
                    window_seconds: crate::ebpf::reclaim::WINDOW.as_secs() as u32,
                    unavailable: String::new(),
                    compaction_unavailable: compaction.unwrap_or_default(),
                    degraded: degraded.unwrap_or_default(),
                }
            }
            Err(reason) => StallSummaries {
                summaries: Vec::new(),
                window_seconds: 0,
                unavailable: reason,
                compaction_unavailable: String::new(),
                degraded: String::new(),
            },
        }
    }

    fn run_action(
        &self,
        id: u64,
        name: &'static str,
        action: &helper_request::Action,
        peer: u32,
        actions: &Arc<AtomicUsize>,
    ) -> HelperReply {
        let started = Instant::now();
        let reply = self.run_registered(id, name, action, actions);
        let outcome = match &reply.outcome {
            Some(Outcome::Failure(f)) => FailureKind::try_from(f.kind)
                .map(|k| k.as_str_name())
                .unwrap_or("FAILED"),
            _ => "ok",
        };
        // One structured journal line per action call.
        eprintln!(
            "{{\"action\":{name:?},\"peer_uid\":{peer},\"outcome\":{outcome:?},\"duration_ms\":{}}}",
            started.elapsed().as_millis()
        );
        reply
    }

    fn run_registered(
        &self,
        id: u64,
        name: &'static str,
        action: &helper_request::Action,
        actions: &Arc<AtomicUsize>,
    ) -> HelperReply {
        let Some(registered) = catalogue::registry().into_iter().find(|r| r.name == name) else {
            return reply_failure(id, FailureKind::Unsupported, "action is not registered");
        };
        if let Err(reason) = (registered.available)(&self.env) {
            return reply_failure(id, FailureKind::Unsupported, reason);
        }
        let restarting = || {
            reply_failure(
                id,
                FailureKind::Refused,
                "the helper is restarting onto a new build and takes no new action; ask again in a few seconds",
            )
        };
        if self.env.draining.load(Ordering::SeqCst) {
            return restarting();
        }
        let Some(slot) = Slot::take(actions, MAX_ACTIONS) else {
            return reply_failure(id, FailureKind::Refused, "the helper is busy");
        };
        // Again, now that the slot is held: a restart that began between the
        // check and the slot is waiting for the count this action just raised.
        if self.env.draining.load(Ordering::SeqCst) {
            return restarting();
        }
        let timeout = registered.timeout;
        let (tx, rx) = mpsc::channel();
        // Not a bare copy: a later action with a heap field must still compile.
        #[allow(clippy::clone_on_copy)]
        let action = action.clone();
        let mut env = self.env.clone();
        env.cancelled = Default::default();
        env.restart = Default::default();
        let cancelled = env.cancelled.clone();
        let restart = env.restart.clone();
        let counter = actions.clone();
        std::thread::spawn(move || {
            let _slot = slot; // held until the action ends, even past its timeout
                              // Every child the action runs is bounded by what is left of this.
            crate::budget::start(timeout);
            let Registered { invoke, .. } = registered;
            let ran = std::panic::AssertUnwindSafe(|| invoke(&action, &env));
            let _ = tx.send(std::panic::catch_unwind(ran).unwrap_or_else(|panic| {
                Some(Err(Failure::new(
                    FailureKind::Failed,
                    format!(
                        "the action crashed ({}); what it had done by then is unknown",
                        crate::panic_text(&*panic)
                    ),
                )))
            }));
        });
        let received = rx.recv_timeout(timeout);
        if restart.load(std::sync::atomic::Ordering::SeqCst) {
            exit_when_idle(counter, self.env.draining.clone());
        }
        match received {
            Ok(Some(Ok(outcome))) => HelperReply {
                id,
                outcome: Some(outcome),
            },
            Ok(Some(Err(failure))) => HelperReply {
                id,
                outcome: Some(Outcome::Failure(failure)),
            },
            Ok(None) => reply_failure(id, FailureKind::Unsupported, "no handler"),
            Err(_) => {
                cancelled.store(true, std::sync::atomic::Ordering::SeqCst);
                reply_failure(
                    id,
                    FailureKind::Failed,
                    "the action timed out; its outcome is unknown and it may still complete",
                )
            }
        }
    }

    fn hello(&self) -> HelloReply {
        let mut capabilities = Vec::new();
        let mut unavailable = Vec::new();
        let registry = catalogue::registry();
        for spec in catalogue::SPECS
            .iter()
            .filter(|s| catalogue::hosts(self.unit, s))
            .filter(|s| catalogue::on_platform(self.env.platform, s))
        {
            let status = match registry.iter().find(|r| r.name == spec.name) {
                Some(r) => (r.available)(&self.env),
                // Protocol plumbing says for itself; an action the registry has
                // not been given yet is reported, not hidden.
                None => catalogue::plumbing_status(spec.name)
                    .unwrap_or_else(|| Err("not implemented in this build".to_string())),
            };
            match status {
                Ok(()) => capabilities.push(spec.capability.to_string()),
                Err(reason) => unavailable.push(Unavailable {
                    capability: spec.capability.to_string(),
                    reason,
                }),
            }
        }
        // Probes are not actions: each is a capability of its own (`ebpf.oom`)
        // that is offered when it attached and otherwise says why not.
        for (capability, status) in self.probes.report() {
            match status {
                Ok(()) => capabilities.push(capability.to_string()),
                // A probe that does not apply to this node (no RoCE links) is
                // absent, not faulted: it is neither offered nor listed as
                // something that failed.
                Err(reason) if reason.starts_with(crate::ebpf::NOT_APPLICABLE) => {}
                Err(reason) => unavailable.push(Unavailable {
                    capability: capability.to_string(),
                    reason,
                }),
            }
        }
        HelloReply {
            protocol_version: crate::PROTOCOL_VERSION,
            helper_version: crate::VERSION.to_string(),
            binary_sha256: executable_sha256().to_string(),
            unit: self.unit as i32,
            capabilities,
            unavailable,
            update_mode: self.env.update.mode().name().to_string(),
        }
    }
}

fn write_frame(stream: &mut UnixStream, reply: &HelperReply) -> std::io::Result<()> {
    let body = reply.encode_to_vec();
    stream.write_all(&(body.len() as u32).to_be_bytes())?;
    stream.write_all(&body)?;
    stream.flush()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_drain_that_is_never_followed_by_a_restart_ends_by_itself() {
        let flag = Arc::new(std::sync::atomic::AtomicBool::new(false));
        begin_drain(&flag, Duration::from_millis(150));
        assert!(flag.load(Ordering::SeqCst), "draining from the start");
        std::thread::sleep(Duration::from_millis(600));
        assert!(
            !flag.load(Ordering::SeqCst),
            "the helper takes actions again"
        );
    }
}
