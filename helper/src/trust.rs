//! The helper's trust chain (#299): what an update must prove before it is
//! installed. Two offline root keys sign a short certificate for a release key;
//! the release key signs each bundle. Everything here is pure: no clock, no
//! network, no state. The `min_serial` the caller passes in, and the version
//! comparison, the copy and the repoint, belong to the update action (#302).
//!
//! Encodings (every length a 4-byte big-endian integer, so no boundary is
//! ambiguous):
//!
//! * signed bundle message: `"spark-pulse-helper-v1" || len(target) target ||
//!   len(version) version || protocol_version (4 bytes BE) || sha256(binary)`.
//! * certificate: `"spark-pulse-helper-cert-v1" || serial (8 BE) ||
//!   public_key (32) || len(scope) scope || issued_unix (8 BE, signed) ||
//!   min_serial_ratchet (8 BE)`.
//! * a `.cert` file is the encoded certificate followed by the 64-byte root
//!   signature over it; a `.sig` file is the 64-byte bundle signature.

use ed25519_dalek::{Signature, VerifyingKey};
use sha2::{Digest, Sha256};

pub const BUNDLE_TAG: &[u8] = b"spark-pulse-helper-v1";
pub const CERT_TAG: &[u8] = b"spark-pulse-helper-cert-v1";
/// The only scope a certificate may carry today: it signs helper releases.
pub const SCOPE: &str = "helper-release";

/// The roots this build trusts: `trust/roots.pub` (empty until the key
/// ceremony, #297), or the test roots under `cfg(test)` and never otherwise.
#[cfg(not(test))]
const ROOTS_TEXT: &str = include_str!(concat!(env!("OUT_DIR"), "/roots.pub"));
#[cfg(test)]
const ROOTS_TEXT: &str = include_str!("../trust/test-roots.pub");

pub type Key = [u8; 32];

pub fn compiled_roots() -> Vec<Key> {
    // `build.rs` refuses a malformed roots file, so this cannot fail; if it
    // somehow did, an empty set refuses every update rather than panicking a
    // root service.
    parse_roots(ROOTS_TEXT).unwrap_or_default()
}

/// A roots file: one 64-hex-digit public key per line; `#` starts a comment.
pub fn parse_roots(text: &str) -> Result<Vec<Key>, String> {
    let mut roots = Vec::new();
    for line in text.lines() {
        let line = line.split('#').next().unwrap_or("").trim();
        if line.is_empty() {
            continue;
        }
        if line.len() != 64 || !line.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err(format!("not a 64-digit hex public key: {line}"));
        }
        let bytes = from_hex(line)?;
        roots.push(Key::try_from(bytes.as_slice()).map_err(|_| format!("not 32 bytes: {line}"))?);
    }
    Ok(roots)
}

pub fn from_hex(text: &str) -> Result<Vec<u8>, String> {
    if text.len() % 2 != 0 || !text.is_ascii() {
        return Err(format!("not hex: {text}"));
    }
    (0..text.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&text[i..i + 2], 16).map_err(|_| format!("not hex: {text}")))
        .collect()
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Reason {
    NoRoots,
    MalformedCert,
    UntrustedRoot,
    UnsupportedScope,
    InvalidRatchet,
    Revoked,
    MalformedSignature,
    BadSignature,
}

impl Reason {
    /// The stable name the test vectors use.
    pub fn name(self) -> &'static str {
        match self {
            Reason::NoRoots => "no_roots",
            Reason::MalformedCert => "malformed_cert",
            Reason::UntrustedRoot => "untrusted_root",
            Reason::UnsupportedScope => "unsupported_scope",
            Reason::InvalidRatchet => "invalid_ratchet",
            Reason::Revoked => "revoked",
            Reason::MalformedSignature => "malformed_signature",
            Reason::BadSignature => "bad_signature",
        }
    }

    pub fn message(self) -> &'static str {
        match self {
            Reason::NoRoots => "no trust roots compiled in",
            Reason::MalformedCert => "the certificate is malformed",
            Reason::UntrustedRoot => "the certificate is not signed by a trusted root",
            Reason::UnsupportedScope => "the certificate is not scoped to helper releases",
            Reason::InvalidRatchet => {
                "the certificate raises the minimum serial above its own serial"
            }
            Reason::Revoked => "the certificate's serial is below the minimum accepted serial",
            Reason::MalformedSignature => "the bundle signature is malformed",
            Reason::BadSignature => {
                "the bundle signature does not match this target, version, protocol and binary"
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Refusal {
    pub reason: Reason,
}

impl std::fmt::Display for Refusal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.reason.message())
    }
}

impl std::error::Error for Refusal {}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Verified {
    pub serial: u64,
    pub min_serial_ratchet: u64,
}

pub struct Certificate {
    pub serial: u64,
    pub public_key: Key,
    pub scope: String,
    pub issued_unix: i64,
    pub min_serial_ratchet: u64,
}

fn put(out: &mut Vec<u8>, field: &[u8]) {
    out.extend_from_slice(&(field.len() as u32).to_be_bytes());
    out.extend_from_slice(field);
}

pub fn bundle_message(
    target: &str,
    version: &str,
    protocol_version: u32,
    binary_sha256: &[u8; 32],
) -> Vec<u8> {
    let mut m = BUNDLE_TAG.to_vec();
    put(&mut m, target.as_bytes());
    put(&mut m, version.as_bytes());
    m.extend_from_slice(&protocol_version.to_be_bytes());
    m.extend_from_slice(binary_sha256);
    m
}

pub fn sha256(bytes: &[u8]) -> [u8; 32] {
    Sha256::digest(bytes).into()
}

impl Certificate {
    pub fn encode(&self) -> Vec<u8> {
        let mut m = CERT_TAG.to_vec();
        m.extend_from_slice(&self.serial.to_be_bytes());
        m.extend_from_slice(&self.public_key);
        put(&mut m, self.scope.as_bytes());
        m.extend_from_slice(&self.issued_unix.to_be_bytes());
        m.extend_from_slice(&self.min_serial_ratchet.to_be_bytes());
        m
    }

    /// Decode an encoded certificate, refusing trailing bytes.
    pub fn decode(bytes: &[u8]) -> Option<Certificate> {
        let mut r = bytes.strip_prefix(CERT_TAG)?;
        let mut take = |n: usize| -> Option<&[u8]> {
            if r.len() < n {
                return None;
            }
            let (head, tail) = r.split_at(n);
            r = tail;
            Some(head)
        };
        let serial = u64::from_be_bytes(take(8)?.try_into().ok()?);
        let public_key = Key::try_from(take(32)?).ok()?;
        let len = u32::from_be_bytes(take(4)?.try_into().ok()?) as usize;
        let scope = String::from_utf8(take(len)?.to_vec()).ok()?;
        let issued_unix = i64::from_be_bytes(take(8)?.try_into().ok()?);
        let min_serial_ratchet = u64::from_be_bytes(take(8)?.try_into().ok()?);
        if !r.is_empty() {
            return None;
        }
        Some(Certificate {
            serial,
            public_key,
            scope,
            issued_unix,
            min_serial_ratchet,
        })
    }
}

fn refuse(reason: Reason) -> Refusal {
    Refusal { reason }
}

fn verify(key: &Key, message: &[u8], sig: &[u8; 64]) -> bool {
    match VerifyingKey::from_bytes(key) {
        Ok(k) => k
            .verify_strict(message, &Signature::from_bytes(sig))
            .is_ok(),
        Err(_) => false,
    }
}

/// Verify a `.cert` file against the roots, then a bundle signature against
/// the certificate's key. Refuses with a named reason; accepts with the
/// certificate's serial and the ratchet the caller may raise `min_serial` to.
#[allow(clippy::too_many_arguments)]
pub fn verify_bundle(
    roots: &[Key],
    min_serial: u64,
    expected_target: &str,
    expected_protocol: u32,
    binary_sha256: &[u8; 32],
    version: &str,
    sig: &[u8],
    cert: &[u8],
) -> Result<Verified, Refusal> {
    if roots.is_empty() {
        return Err(refuse(Reason::NoRoots));
    }
    if cert.len() <= 64 {
        return Err(refuse(Reason::MalformedCert));
    }
    let (encoded, root_sig) = cert.split_at(cert.len() - 64);
    let root_sig: &[u8; 64] = root_sig.try_into().expect("split at len - 64");
    let parsed = Certificate::decode(encoded).ok_or(refuse(Reason::MalformedCert))?;
    if !roots.iter().any(|root| verify(root, encoded, root_sig)) {
        return Err(refuse(Reason::UntrustedRoot));
    }
    // An authentic certificate that would lock out its own release.
    if parsed.min_serial_ratchet > parsed.serial {
        return Err(refuse(Reason::InvalidRatchet));
    }
    if parsed.scope != SCOPE {
        return Err(refuse(Reason::UnsupportedScope));
    }
    if parsed.serial < min_serial {
        return Err(refuse(Reason::Revoked));
    }
    let sig: &[u8; 64] = sig
        .try_into()
        .map_err(|_| refuse(Reason::MalformedSignature))?;
    let message = bundle_message(expected_target, version, expected_protocol, binary_sha256);
    if !verify(&parsed.public_key, &message, sig) {
        return Err(refuse(Reason::BadSignature));
    }
    Ok(Verified {
        serial: parsed.serial,
        min_serial_ratchet: parsed.min_serial_ratchet,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_test_build_trusts_exactly_the_test_roots() {
        assert_eq!(compiled_roots().len(), 2);
    }

    #[test]
    fn empty_roots_refuse_everything_by_name() {
        let r = verify_bundle(&[], 0, "t", 1, &[0; 32], "1", &[0; 64], &[0; 100]).unwrap_err();
        assert_eq!(r.reason, Reason::NoRoots);
        assert_eq!(r.to_string(), "no trust roots compiled in");
    }

    #[test]
    fn a_certificate_round_trips() {
        let c = Certificate {
            serial: 3,
            public_key: [7; 32],
            scope: SCOPE.into(),
            issued_unix: -5,
            min_serial_ratchet: 2,
        };
        let back = Certificate::decode(&c.encode()).unwrap();
        assert_eq!(
            (back.serial, back.issued_unix, back.min_serial_ratchet),
            (3, -5, 2)
        );
        let mut extra = c.encode();
        extra.push(0);
        assert!(Certificate::decode(&extra).is_none());
    }
}
