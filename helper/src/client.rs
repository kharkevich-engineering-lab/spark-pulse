//! A minimal client: the harness's `hello`, and the integration tests.

use crate::proto::{HelperReply, HelperRequest};
use prost::Message;
use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::time::Duration;

/// Send one request and read the one reply. `Ok(None)` means the server closed
/// the connection without answering.
pub fn call(socket: &Path, request: &HelperRequest) -> std::io::Result<Option<HelperReply>> {
    call_raw(socket, &request.encode_to_vec())
}

/// As [`call`] with a body the caller built, for the malformed cases.
pub fn call_raw(socket: &Path, body: &[u8]) -> std::io::Result<Option<HelperReply>> {
    let mut stream = UnixStream::connect(socket)?;
    stream.set_read_timeout(Some(Duration::from_secs(10)))?;
    stream.write_all(&(body.len() as u32).to_be_bytes())?;
    stream.write_all(body)?;
    read_reply(&mut stream)
}

/// Send a bare length prefix and nothing else (an oversize frame).
pub fn call_length_only(socket: &Path, len: u32) -> std::io::Result<Option<HelperReply>> {
    let mut stream = UnixStream::connect(socket)?;
    stream.set_read_timeout(Some(Duration::from_secs(10)))?;
    stream.write_all(&len.to_be_bytes())?;
    read_reply(&mut stream)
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
