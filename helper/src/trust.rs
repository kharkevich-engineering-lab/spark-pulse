//! The helper's trust chain (#299, #349): what an update must prove before it
//! is installed. Two offline root keys sign a short certificate for a release
//! key; the release key signs each bundle. Everything here is pure: no clock,
//! no network, no state. The `min_serial` the caller passes in, and the
//! version comparison, the copy and the repoint, belong to the update action
//! (#302).
//!
//! **Every key is a pair and every signature is a pair, and both halves must
//! verify**: Ed25519 (the mature half) and ML-DSA-65, FIPS 204 (the quantum
//! half). There is no fallback to either alone; a bundle signed with one half
//! is refused. Each half signs under a context naming the level, so a
//! signature cannot be lifted from one level to another: ML-DSA takes the
//! context natively, Ed25519 signs `context || 0x00 || message`.
//!
//! Sizes are fixed and checked before anything is parsed: a public key is 32 +
//! 1952 bytes, a signature 64 + 3309.
//!
//! Encodings (every length a 4-byte big-endian integer, so no boundary is
//! ambiguous):
//!
//! * signed bundle message: `len(target) target || len(version) version ||
//!   protocol_version (4 bytes BE) || sha256(binary)`, under [`BUNDLE_CONTEXT`].
//! * certificate: `serial (8 BE) || public_key (1984) || len(scope) scope ||
//!   issued_unix (8 BE, signed) || min_serial_ratchet (8 BE)`, under
//!   [`CERT_CONTEXT`].
//! * a `.cert` file is the encoded certificate followed by the 3373-byte root
//!   signature over it; a `.sig` file is the 3373-byte bundle signature.

use ed25519_dalek::{Signature as EdSignature, VerifyingKey as EdKey};
use ml_dsa::{
    EncodedSignature, EncodedVerifyingKey, MlDsa65, Signature as PqSignature, VerifyingKey as PqKey,
};

use sha2::{Digest, Sha256};

/// The context each level's component signatures are made under.
pub const BUNDLE_CONTEXT: &[u8] = b"spark-pulse-helper/bundle/v2";
pub const CERT_CONTEXT: &[u8] = b"spark-pulse-helper/root-cert/v2";
/// The only scope a certificate may carry today: it signs helper releases.
pub const SCOPE: &str = "helper-release";

pub const ED_KEY_LEN: usize = 32;
pub const PQ_KEY_LEN: usize = 1952;
pub const KEY_LEN: usize = ED_KEY_LEN + PQ_KEY_LEN;
pub const ED_SIG_LEN: usize = 64;
pub const PQ_SIG_LEN: usize = 3309;
pub const SIG_LEN: usize = ED_SIG_LEN + PQ_SIG_LEN;

/// The roots this build trusts: `trust/roots.pub` (empty until the key
/// ceremony, #297), or the test roots under `cfg(test)` and never otherwise.
#[cfg(not(test))]
const ROOTS_TEXT: &str = include_str!(concat!(env!("OUT_DIR"), "/roots.pub"));
#[cfg(test)]
const ROOTS_TEXT: &str = include_str!("../trust/test-roots.pub");

/// A public key: the Ed25519 half and the ML-DSA-65 half, both required.
#[derive(Clone, PartialEq, Eq)]
pub struct Key {
    pub ed25519: [u8; ED_KEY_LEN],
    pub ml_dsa: Vec<u8>,
}

impl std::fmt::Debug for Key {
    /// A short fingerprint, not 3968 hex digits of a log line.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let digest = sha256(&self.to_bytes());
        let short: String = digest[..8].iter().map(|b| format!("{b:02x}")).collect();
        write!(f, "Key(sha256:{short})")
    }
}

impl Key {
    /// Exactly [`KEY_LEN`] bytes, Ed25519 half first; any other length is no key.
    pub fn from_bytes(bytes: &[u8]) -> Option<Key> {
        if bytes.len() != KEY_LEN {
            return None;
        }
        let (ed, pq) = bytes.split_at(ED_KEY_LEN);
        Some(Key {
            ed25519: ed.try_into().ok()?,
            ml_dsa: pq.to_vec(),
        })
    }

    pub fn to_bytes(&self) -> Vec<u8> {
        let mut out = self.ed25519.to_vec();
        out.extend_from_slice(&self.ml_dsa);
        out
    }
}

pub fn compiled_roots() -> Vec<Key> {
    // `build.rs` refuses a malformed roots file, so this cannot fail; if it
    // somehow did, an empty set refuses every update rather than panicking a
    // root service.
    parse_roots(ROOTS_TEXT).unwrap_or_default()
}

/// A roots file: one public key per line as `KEY_LEN * 2` hex digits; `#`
/// starts a comment.
pub fn parse_roots(text: &str) -> Result<Vec<Key>, String> {
    let mut roots = Vec::new();
    for line in text.lines() {
        let line = line.split('#').next().unwrap_or("").trim();
        if line.is_empty() {
            continue;
        }
        if line.len() != KEY_LEN * 2 || !line.bytes().all(|b| b.is_ascii_hexdigit()) {
            let shown: String = line.chars().take(16).collect();
            return Err(format!(
                "not a {}-digit hex public key: {shown}...",
                KEY_LEN * 2
            ));
        }
        let bytes = from_hex(line)?;
        let key = Key::from_bytes(&bytes).ok_or("not a public key")?;
        // A root whose Ed25519 half is no usable point can never verify
        // anything: refuse it here rather than ship a helper that trusts it.
        match EdKey::from_bytes(&key.ed25519) {
            Ok(k) if !k.is_weak() => {}
            _ => return Err("the Ed25519 half of a root is not a valid public key".to_string()),
        }
        roots.push(key);
    }
    Ok(roots)
}

pub fn from_hex(text: &str) -> Result<Vec<u8>, String> {
    if text.len() % 2 != 0 || !text.is_ascii() {
        return Err("not hex".to_string());
    }
    (0..text.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&text[i..i + 2], 16).map_err(|_| "not hex".to_string()))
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

/// Which half of a composite signature did not verify.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Component {
    Ed25519,
    MlDsa,
    Both,
}

impl Component {
    pub fn name(self) -> &'static str {
        match self {
            Component::Ed25519 => "ed25519",
            Component::MlDsa => "ml-dsa-65",
            Component::Both => "ed25519 and ml-dsa-65",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Refusal {
    pub reason: Reason,
    /// For a signature refusal, the half that failed.
    pub component: Option<Component>,
}

impl std::fmt::Display for Refusal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.reason.message())?;
        match self.component {
            Some(c) => write!(f, " ({} did not verify)", c.name()),
            None => Ok(()),
        }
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
    let mut m = Vec::new();
    put(&mut m, target.as_bytes());
    put(&mut m, version.as_bytes());
    m.extend_from_slice(&protocol_version.to_be_bytes());
    m.extend_from_slice(binary_sha256);
    m
}

pub fn sha256(bytes: &[u8]) -> [u8; 32] {
    Sha256::digest(bytes).into()
}

/// What the Ed25519 half signs: the level's context, a separator, the message.
/// (ML-DSA takes its context natively.)
pub fn ed25519_input(context: &[u8], message: &[u8]) -> Vec<u8> {
    let mut m = context.to_vec();
    m.push(0);
    m.extend_from_slice(message);
    m
}

impl Certificate {
    pub fn encode(&self) -> Vec<u8> {
        let mut m = Vec::new();
        m.extend_from_slice(&self.serial.to_be_bytes());
        m.extend_from_slice(&self.public_key.to_bytes());
        put(&mut m, self.scope.as_bytes());
        m.extend_from_slice(&self.issued_unix.to_be_bytes());
        m.extend_from_slice(&self.min_serial_ratchet.to_be_bytes());
        m
    }

    /// Decode an encoded certificate, refusing trailing bytes.
    pub fn decode(bytes: &[u8]) -> Option<Certificate> {
        let mut r = bytes;
        let mut take = |n: usize| -> Option<&[u8]> {
            if r.len() < n {
                return None;
            }
            let (head, tail) = r.split_at(n);
            r = tail;
            Some(head)
        };
        let serial = u64::from_be_bytes(take(8)?.try_into().ok()?);
        let public_key = Key::from_bytes(take(KEY_LEN)?)?;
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
    Refusal {
        reason,
        component: None,
    }
}

/// The Ed25519 half: `verify_strict` only, which also refuses a signature whose
/// `S` is not canonical and a public key of small order. Held to fixed vectors
/// by `ed25519_vectors`, so a change of the library's major version is seen
/// answering the same.
fn ed_verify(key: &[u8; ED_KEY_LEN], message: &[u8], sig: &[u8; ED_SIG_LEN]) -> bool {
    EdKey::from_bytes(key).is_ok_and(|k| {
        k.verify_strict(message, &EdSignature::from_bytes(sig))
            .is_ok()
    })
}

/// Both halves are always evaluated, so the refusal can say which failed.
/// `sig` must be exactly [`SIG_LEN`] bytes (the caller checks).
fn verify_pair(key: &Key, context: &[u8], message: &[u8], sig: &[u8]) -> Result<(), Component> {
    let (ed_sig, pq_sig) = sig.split_at(ED_SIG_LEN);
    let ed_ok = <&[u8; ED_SIG_LEN]>::try_from(ed_sig)
        .is_ok_and(|s| ed_verify(&key.ed25519, &ed25519_input(context, message), s));
    let pq_ok = (|| {
        let enc = EncodedVerifyingKey::<MlDsa65>::try_from(key.ml_dsa.as_slice()).ok()?;
        let sig_enc = EncodedSignature::<MlDsa65>::try_from(pq_sig).ok()?;
        let sig = PqSignature::<MlDsa65>::decode(&sig_enc)?;
        Some(PqKey::<MlDsa65>::decode(&enc).verify_with_context(message, context, &sig))
    })()
    .unwrap_or(false);
    match (ed_ok, pq_ok) {
        (true, true) => Ok(()),
        (false, true) => Err(Component::Ed25519),
        (true, false) => Err(Component::MlDsa),
        (false, false) => Err(Component::Both),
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
    if cert.len() <= SIG_LEN {
        return Err(refuse(Reason::MalformedCert));
    }
    let (encoded, root_sig) = cert.split_at(cert.len() - SIG_LEN);
    let parsed = Certificate::decode(encoded).ok_or(refuse(Reason::MalformedCert))?;
    // 1-of-N: when no root verifies, the one that came closest names the
    // failing half.
    let mut closest: Option<Component> = None;
    let mut trusted = false;
    for root in roots {
        match verify_pair(root, CERT_CONTEXT, encoded, root_sig) {
            Ok(()) => {
                trusted = true;
                break;
            }
            Err(c) => {
                if closest.is_none() || closest == Some(Component::Both) {
                    closest = Some(c);
                }
            }
        }
    }
    if !trusted {
        return Err(Refusal {
            reason: Reason::UntrustedRoot,
            component: closest,
        });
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
    if sig.len() != SIG_LEN {
        return Err(refuse(Reason::MalformedSignature));
    }
    let message = bundle_message(expected_target, version, expected_protocol, binary_sha256);
    verify_pair(&parsed.public_key, BUNDLE_CONTEXT, &message, sig).map_err(|c| Refusal {
        reason: Reason::BadSignature,
        component: Some(c),
    })?;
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
        let r = verify_bundle(&[], 0, "t", 1, &[0; 32], "1", &[0; SIG_LEN], &[0; 100]).unwrap_err();
        assert_eq!(r.reason, Reason::NoRoots);
        assert_eq!(r.to_string(), "no trust roots compiled in");
    }

    #[test]
    fn a_certificate_round_trips() {
        let c = Certificate {
            serial: 3,
            public_key: Key::from_bytes(&[7; KEY_LEN]).unwrap(),
            scope: SCOPE.into(),
            issued_unix: -5,
            min_serial_ratchet: 2,
        };
        let back = Certificate::decode(&c.encode()).unwrap();
        assert_eq!(
            (back.serial, back.issued_unix, back.min_serial_ratchet),
            (3, -5, 2)
        );
        assert_eq!(back.public_key, c.public_key);
        let mut extra = c.encode();
        extra.push(0);
        assert!(Certificate::decode(&extra).is_none());
    }

    #[test]
    fn a_key_debug_prints_a_short_fingerprint() {
        let shown = format!("{:?}", Key::from_bytes(&[7; KEY_LEN]).unwrap());
        assert!(
            shown.starts_with("Key(sha256:") && shown.len() < 40,
            "{shown}"
        );
    }

    #[test]
    fn a_root_with_a_small_order_ed25519_half_is_refused() {
        let mut identity = vec![0u8; KEY_LEN];
        identity[0] = 1; // y = 1: the neutral point
        let hex: String = identity.iter().map(|b| format!("{b:02x}")).collect();
        assert!(parse_roots(&hex).is_err());
    }

    /// RFC 8032 section 7.1, test 1 (empty message) and test 2's key, and the
    /// three ways a signature that is "valid" under looser rules is refused.
    mod ed25519_vectors {
        use super::super::*;

        fn hex<const N: usize>(text: &str) -> [u8; N] {
            from_hex(text).unwrap().try_into().unwrap()
        }

        const PK1: &str = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a";
        const PK2: &str = "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c";
        const SIG1: &str = "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155\
                            5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b";
        // The same signature with S replaced by S + L: the same point equation,
        // a scalar that is not reduced.
        const SIG1_NON_CANONICAL: &str = "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155\
                                          4c8c7872aa064e049dbb3013fbf29380d25bf5f0595bbe24655141438e7a101b";
        // A = R = the neutral point, S = 0: verifies for any message under the
        // unstrict equation, which is why a small-order key is refused.
        const SMALL_ORDER_KEY: &str =
            "0100000000000000000000000000000000000000000000000000000000000000";
        const SMALL_ORDER_SIG: &str = "0100000000000000000000000000000000000000000000000000000000000000\
                                       0000000000000000000000000000000000000000000000000000000000000000";

        #[test]
        fn a_signature_that_must_verify_does() {
            assert!(ed_verify(&hex(PK1), b"", &hex(SIG1)));
        }

        #[test]
        fn a_wrong_key_an_altered_message_a_non_canonical_signature_and_a_small_order_key_are_refused(
        ) {
            assert!(!ed_verify(&hex(PK2), b"", &hex(SIG1)), "wrong key");
            assert!(
                !ed_verify(&hex(PK1), b"\x00", &hex(SIG1)),
                "altered message"
            );
            assert!(
                !ed_verify(&hex(PK1), b"", &hex(SIG1_NON_CANONICAL)),
                "non-canonical S"
            );
            assert!(
                !ed_verify(&hex(SMALL_ORDER_KEY), b"any message", &hex(SMALL_ORDER_SIG)),
                "small-order key"
            );
        }

        #[test]
        fn a_flipped_bit_in_the_signature_is_refused() {
            let mut sig: [u8; ED_SIG_LEN] = hex(SIG1);
            sig[10] ^= 1;
            assert!(!ed_verify(&hex(PK1), b"", &sig));
        }
    }

    #[test]
    fn a_key_has_exactly_one_length() {
        assert!(Key::from_bytes(&[0; KEY_LEN]).is_some());
        assert!(Key::from_bytes(&[0; KEY_LEN - 1]).is_none());
        assert!(Key::from_bytes(&[0; ED_KEY_LEN]).is_none());
        assert!(Key::from_bytes(&[0; KEY_LEN + 1]).is_none());
    }

    #[test]
    fn the_context_separates_the_ed25519_input() {
        assert_ne!(
            ed25519_input(BUNDLE_CONTEXT, b"m"),
            ed25519_input(CERT_CONTEXT, b"m")
        );
    }
}
