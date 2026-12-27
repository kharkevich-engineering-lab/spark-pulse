//! A minimal client: the harness's `hello`, and the integration tests.

use crate::proto::{HelperReply, HelperRequest};
use prost::Message;
use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::time::Duration;

/// Slack on top of the slowest action's own timeout.
const MARGIN: Duration = Duration::from_secs(5);

/// How long a client waits for a reply: the slowest registered action's
/// `TIMEOUT` plus a margin, so the server's timeout reply (not the client's
/// own) is what a slow action produces.
pub fn read_timeout() -> Duration {
    crate::catalogue::longest_timeout() + MARGIN
}

/// How long to wait for the reply to this encoded request: its own action's
/// declared timeout plus the margin, so a short action is not waited for as
/// long as the slowest. A request that does not decode, or names no registered
/// action (`Hello`, `Ping`: answered at once), waits the longest.
pub fn read_timeout_for(request: &[u8]) -> Duration {
    use prost::Message;
    let own = HelperRequest::decode(request)
        .ok()
        .and_then(|r| r.action)
        .map(|a| crate::catalogue::action_name(&a))
        .and_then(|name| {
            crate::catalogue::registry()
                .into_iter()
                .find(|r| r.name == name)
        })
        .map(|r| r.timeout + MARGIN);
    own.unwrap_or_else(read_timeout)
}

/// Send one request and read the one reply. `Ok(None)` means the server closed
/// the connection without answering.
pub fn call(socket: &Path, request: &HelperRequest) -> std::io::Result<Option<HelperReply>> {
    call_raw(socket, &request.encode_to_vec())
}

/// As [`call`] with a body the caller built, for the malformed cases.
pub fn call_raw(socket: &Path, body: &[u8]) -> std::io::Result<Option<HelperReply>> {
    match call_bytes(socket, body, read_timeout())? {
        Some(reply) => HelperReply::decode(reply.as_slice())
            .map(Some)
            .map_err(std::io::Error::other),
        None => Ok(None),
    }
}

/// The largest reply frame a client reads: the server's own request limit, so a
/// misbehaving peer cannot make the caller allocate whatever its length prefix
/// says.
pub const MAX_REPLY: usize = crate::server::MAX_FRAME;

/// As [`call_raw`] for a caller that relays bytes (the agent): the encoded
/// reply is returned undecoded, the wait is `read_timeout`, and a reply longer
/// than [`MAX_REPLY`] is an `InvalidData` error. `Ok(None)` is "closed without
/// a reply"; a timeout is an error of kind `WouldBlock`/`TimedOut`, which is
/// *outcome unknown*, not a refusal.
pub fn call_bytes(
    socket: &Path,
    body: &[u8],
    read_timeout: Duration,
) -> std::io::Result<Option<Vec<u8>>> {
    let mut stream = UnixStream::connect(socket)?;
    exchange(&mut stream, body, read_timeout).map_err(|(_, e)| e)
}

/// Which half of a request failed, so a caller can tell a request that was
/// never sent from one that may have been carried out.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Phase {
    /// The request was not (fully) written: nothing was acted on.
    Write,
    /// The request was written and the reply did not arrive: **the outcome is
    /// unknown**.
    Read,
}

/// Write one request on a connected stream and read the one reply. `Ok(None)`
/// is "closed without a reply" (the peer check does this).
pub fn exchange(
    stream: &mut UnixStream,
    body: &[u8],
    read_timeout: Duration,
) -> Result<Option<Vec<u8>>, (Phase, std::io::Error)> {
    let wrap = |phase, e| match closed_or::<Vec<u8>>(e) {
        Ok(none) => Ok(none),
        Err(e) => Err((phase, e)),
    };
    if let Err(e) = stream.set_read_timeout(Some(read_timeout)) {
        return wrap(Phase::Write, e);
    }
    // A write to a unit that accepted the connection and reads nothing blocks
    // once the socket buffer is full; bound it like the read.
    if let Err(e) = stream.set_write_timeout(Some(read_timeout)) {
        return wrap(Phase::Write, e);
    }
    let sent = stream
        .write_all(&(body.len() as u32).to_be_bytes())
        .and_then(|()| stream.write_all(body));
    if let Err(e) = sent {
        return wrap(Phase::Write, e);
    }
    read_frame(stream).map_err(|e| (Phase::Read, e))
}

/// Connect to `socket` within `timeout`. The std connect has no bound of its
/// own and blocks on a full backlog; this connects non-blocking, waits at most
/// `timeout` and leaves nothing behind (no thread, no descriptor). A timeout is
/// an error of kind `TimedOut`, and nothing was sent.
pub fn connect(socket: &Path, timeout: Duration) -> std::io::Result<UnixStream> {
    use std::os::unix::ffi::OsStrExt;
    use std::os::unix::io::FromRawFd;
    use std::time::Instant;

    let bytes = socket.as_os_str().as_bytes();
    let mut addr: libc::sockaddr_un = unsafe { std::mem::zeroed() };
    if bytes.len() >= addr.sun_path.len() || bytes.contains(&0) {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            "the socket path does not fit a unix address",
        ));
    }
    addr.sun_family = libc::AF_UNIX as libc::sa_family_t;
    for (slot, byte) in addr.sun_path.iter_mut().zip(bytes) {
        *slot = *byte as libc::c_char;
    }
    let fd = unsafe { libc::socket(libc::AF_UNIX, libc::SOCK_STREAM, 0) };
    if fd < 0 {
        return Err(std::io::Error::last_os_error());
    }
    // Owned from here: dropping it closes the descriptor on every path.
    let stream = unsafe { UnixStream::from_raw_fd(fd) };
    unsafe { libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC) };
    stream.set_nonblocking(true)?;
    let deadline = Instant::now() + timeout;
    loop {
        let rc = unsafe {
            libc::connect(
                fd,
                &addr as *const libc::sockaddr_un as *const libc::sockaddr,
                std::mem::size_of::<libc::sockaddr_un>() as libc::socklen_t,
            )
        };
        if rc == 0 {
            break;
        }
        let err = std::io::Error::last_os_error();
        match err.raw_os_error() {
            Some(libc::EINPROGRESS) => {
                let left = deadline.saturating_duration_since(Instant::now());
                let mut pfd = libc::pollfd {
                    fd,
                    events: libc::POLLOUT,
                    revents: 0,
                };
                let ready = unsafe {
                    libc::poll(&mut pfd, 1, left.as_millis().min(i32::MAX as u128) as i32)
                };
                if ready == 0 {
                    return Err(timed_out());
                }
                if ready < 0 {
                    return Err(std::io::Error::last_os_error());
                }
                if let Some(e) = stream.take_error()? {
                    return Err(e);
                }
                break;
            }
            // A unix socket whose listen backlog is full answers EAGAIN rather
            // than starting a connect; try again until the deadline.
            Some(libc::EAGAIN) | Some(libc::EINTR) => {
                if Instant::now() >= deadline {
                    return Err(timed_out());
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            _ => return Err(err),
        }
    }
    stream.set_nonblocking(false)?;
    Ok(stream)
}

fn timed_out() -> std::io::Error {
    std::io::Error::new(
        std::io::ErrorKind::TimedOut,
        "the helper did not accept the connection in time",
    )
}

/// Send a bare length prefix and nothing else (an oversize frame).
pub fn call_length_only(socket: &Path, len: u32) -> std::io::Result<Option<HelperReply>> {
    let mut stream = UnixStream::connect(socket)?;
    if let Err(e) = stream.set_read_timeout(Some(read_timeout())) {
        return closed_or(e);
    }
    if let Err(e) = stream.write_all(&len.to_be_bytes()) {
        return closed_or(e);
    }
    read_reply(&mut stream)
}

/// A server that closes the connection (the peer check does) can do so before
/// the request is written: that is "closed without a reply", not an error.
fn closed_or<T>(e: std::io::Error) -> std::io::Result<Option<T>> {
    match e.kind() {
        std::io::ErrorKind::BrokenPipe
        | std::io::ErrorKind::ConnectionReset
        | std::io::ErrorKind::ConnectionAborted
        | std::io::ErrorKind::NotConnected => Ok(None),
        // macOS refuses setsockopt on a socket whose peer has already gone.
        std::io::ErrorKind::InvalidInput if cfg!(target_os = "macos") => Ok(None),
        _ => Err(e),
    }
}

fn read_reply(stream: &mut UnixStream) -> std::io::Result<Option<HelperReply>> {
    match read_frame(stream)? {
        Some(body) => HelperReply::decode(body.as_slice())
            .map(Some)
            .map_err(std::io::Error::other),
        None => Ok(None),
    }
}

fn read_frame(stream: &mut UnixStream) -> std::io::Result<Option<Vec<u8>>> {
    let mut len = [0u8; 4];
    match stream.read_exact(&mut len) {
        Ok(()) => {}
        Err(e)
            if matches!(
                e.kind(),
                std::io::ErrorKind::UnexpectedEof | std::io::ErrorKind::ConnectionReset
            ) =>
        {
            return Ok(None)
        }
        Err(e) => return Err(e),
    }
    let len = u32::from_be_bytes(len) as usize;
    if len > MAX_REPLY {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            format!("a reply of {len} bytes is over the {MAX_REPLY} byte limit"),
        ));
    }
    let mut body = vec![0u8; len];
    stream.read_exact(&mut body)?;
    Ok(Some(body))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::net::UnixListener;

    #[test]
    fn connect_reaches_a_listener_and_reports_a_missing_socket() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.sock");
        let missing = connect(&path, Duration::from_secs(1)).unwrap_err();
        assert_eq!(missing.kind(), std::io::ErrorKind::NotFound);
        let _listener = UnixListener::bind(&path).unwrap();
        assert!(connect(&path, Duration::from_secs(1)).is_ok());
    }

    /// A listener that never accepts, with no backlog, fills up; the next
    /// connect must give up at its own bound rather than block.
    #[cfg(target_os = "linux")]
    #[test]
    fn connect_to_a_full_backlog_times_out() {
        use std::os::unix::io::FromRawFd;
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("full.sock");
        let fd = unsafe { libc::socket(libc::AF_UNIX, libc::SOCK_STREAM, 0) };
        let mut addr: libc::sockaddr_un = unsafe { std::mem::zeroed() };
        addr.sun_family = libc::AF_UNIX as libc::sa_family_t;
        for (slot, byte) in addr.sun_path.iter_mut().zip(path.to_str().unwrap().bytes()) {
            *slot = byte as libc::c_char;
        }
        unsafe {
            assert_eq!(
                libc::bind(
                    fd,
                    &addr as *const _ as *const libc::sockaddr,
                    std::mem::size_of::<libc::sockaddr_un>() as libc::socklen_t
                ),
                0
            );
            assert_eq!(libc::listen(fd, 0), 0);
        }
        let _listener = unsafe { UnixListener::from_raw_fd(fd) };
        let mut held = Vec::new();
        let mut timed_out = false;
        for _ in 0..8 {
            match connect(&path, Duration::from_millis(150)) {
                Ok(stream) => held.push(stream),
                Err(e) => {
                    assert_eq!(e.kind(), std::io::ErrorKind::TimedOut, "{e}");
                    timed_out = true;
                    break;
                }
            }
        }
        assert!(timed_out, "the backlog never filled");
    }

    #[test]
    fn a_silent_server_is_a_read_phase_timeout() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("quiet.sock");
        let listener = UnixListener::bind(&path).unwrap();
        let mut stream = connect(&path, Duration::from_secs(1)).unwrap();
        let (_peer, _) = listener.accept().unwrap();
        let (phase, error) = exchange(&mut stream, b"x", Duration::from_millis(100)).unwrap_err();
        assert_eq!(phase, Phase::Read);
        assert!(matches!(
            error.kind(),
            std::io::ErrorKind::TimedOut | std::io::ErrorKind::WouldBlock
        ));
    }
}
