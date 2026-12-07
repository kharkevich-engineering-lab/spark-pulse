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

/// Send one request and read the one reply. `Ok(None)` means the server closed
/// the connection without answering.
pub fn call(socket: &Path, request: &HelperRequest) -> std::io::Result<Option<HelperReply>> {
    call_raw(socket, &request.encode_to_vec())
}

/// As [`call`] with a body the caller built, for the malformed cases.
pub fn call_raw(socket: &Path, body: &[u8]) -> std::io::Result<Option<HelperReply>> {
    let mut stream = UnixStream::connect(socket)?;
    if let Err(e) = stream.set_read_timeout(Some(read_timeout())) {
        return closed_or(e);
    }
    let sent = stream
        .write_all(&(body.len() as u32).to_be_bytes())
        .and_then(|()| stream.write_all(body));
    if let Err(e) = sent {
        return closed_or(e);
    }
    read_reply(&mut stream)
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
fn closed_or(e: std::io::Error) -> std::io::Result<Option<HelperReply>> {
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
    let mut body = vec![0u8; u32::from_be_bytes(len) as usize];
    stream.read_exact(&mut body)?;
    HelperReply::decode(body.as_slice())
        .map(Some)
        .map_err(std::io::Error::other)
}
